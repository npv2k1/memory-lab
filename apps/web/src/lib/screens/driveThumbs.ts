/** Real pictures over the drawn thumbnails of bitmap images: loaded when seen, a few at a time. */
import { blobUrl } from '../core/api';

const PARALLEL = 4;

type Entry = { id: string; version: string; url: string; image: HTMLImageElement | null };

/**
 * `roots`: the containers holding `[data-thumb]` boxes. Call sync() after they were re-rendered and
 * release() when the screen goes away: it frees the copies made when the originals need a key.
 */
export function createThumbs(roots: () => HTMLElement[]) {
  const entries = new Map<string, Entry>(); // by "id:version"; a failed one stays, so it is not asked for again
  const waiting: string[] = [];
  let running = 0;

  const boxes = () => roots().flatMap((root) => [...root.querySelectorAll<HTMLElement>('[data-thumb]')]);
  const keyOf = (box: HTMLElement) => `${box.dataset.thumb}:${box.dataset.version}`;

  const watcher = new IntersectionObserver(
    (seen) => {
      for (const { isIntersecting, target } of seen) {
        if (!isIntersecting) continue;
        watcher.unobserve(target);
        request(target as HTMLElement);
      }
    },
    { rootMargin: '200px' },
  );

  function free(entry: Entry) {
    if (entry.url.startsWith('blob:')) URL.revokeObjectURL(entry.url);
    entry.url = '';
  }

  /** The picture takes the place of the drawing, so that transparent parts show the plain box. */
  function paint(box: HTMLElement, image: HTMLImageElement) {
    if (box.querySelector('img')) return;
    box.querySelector('.ml-art, .ml-thumb__page')?.remove();
    // The loaded element itself where it is free, so nothing is fetched again; a copy for a second place.
    box.append(image.isConnected ? image.cloneNode() : image);
  }

  function request(box: HTMLElement) {
    const key = keyOf(box);
    if (entries.has(key)) return;
    entries.set(key, { id: box.dataset.thumb!, version: box.dataset.version!, url: '', image: null });
    waiting.push(key);
    pump();
  }

  async function load(key: string, entry: Entry) {
    running++;
    try {
      entry.url = await blobUrl(entry.id, entry.version);
      const image = new Image();
      image.alt = ''; // the file name stands next to it
      image.className = 'ml-thumb__image';
      image.src = entry.url;
      await image.decode();
      if (entries.get(key) === entry) {
        entry.image = image;
        for (const box of boxes()) if (keyOf(box) === key) paint(box, image);
      }
    } catch {
      free(entry); // not readable as a picture: the drawing stays
    }
    if (entries.get(key) !== entry) free(entry); // left the screen while loading
    running--;
    pump();
  }

  function pump() {
    while (running < PARALLEL && waiting.length) {
      const key = waiting.shift()!;
      const entry = entries.get(key);
      if (entry) load(key, entry);
    }
  }

  function release() {
    watcher.disconnect();
    for (const entry of entries.values()) free(entry);
    entries.clear();
    waiting.length = 0;
  }

  function sync() {
    const present = boxes();
    const keys = new Set(present.map(keyOf));
    for (const [key, entry] of entries) {
      if (keys.has(key)) continue;
      free(entry);
      entries.delete(key);
    }
    watcher.disconnect();
    for (const box of present) {
      if (box.querySelector('img')) continue;
      const entry = entries.get(keyOf(box));
      if (!entry) watcher.observe(box);
      else if (entry.image) paint(box, entry.image);
    }
  }

  return { sync, release };
}
