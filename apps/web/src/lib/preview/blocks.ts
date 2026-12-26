/** DOCX: the text blocks of the last reading, laid out as a page. */
import { esc } from '../core/dom';
import { fold } from './match';
import type { Chunk, Host, PreviewOf, Viewer } from './types';

export function blocksViewer(host: Host, preview: PreviewOf<'blocks'>): Viewer {
  const tagOf = (type: string) => (/title|heading|header/i.test(type) ? 'h2' : /table/i.test(type) ? 'pre' : 'p');
  host.stage.innerHTML = `<div class="fp-scroll fp-pages-bg" tabindex="0" role="region" aria-label="Nội dung tài liệu">
    <p class="fp-note" role="status">Bản xem trước chỉ gồm chữ đã đọc từ tệp, không giữ nguyên trình bày.</p>
    <article class="ml-page fp-docx">${preview.blocks
      .map((block) => {
        const tag = tagOf(block.type);
        return `<${tag} data-block${/list/i.test(block.type) ? ' class="is-item"' : ''}>${esc(block.text)}</${tag}>`;
      })
      .join('')}</article></div>`;
  const scroller = host.stage.querySelector<HTMLElement>('.fp-scroll')!;
  const elements = [...host.stage.querySelectorAll<HTMLElement>('[data-block]')];
  const folded = preview.blocks.map((block) => fold(block.text).text);

  function select(chunk: Chunk | null) {
    host.stage.querySelector('.fp-mark__badge')?.remove();
    host.stage.querySelectorAll('.fp-docx .ml-chunk-mark').forEach((frame) => frame.replaceWith(...frame.childNodes));
    if (!chunk) return;
    const needle = fold(chunk.text).text;
    // A block belongs to the chunk when it lies inside it, or when a long block holds the whole chunk.
    const found = elements.filter((_, i) => folded[i] && (needle.includes(folded[i]) || folded[i].includes(needle)));
    if (!found.length) return;
    // One frame for each run of neighbouring blocks.
    let frame: HTMLElement | null = null;
    for (const el of found) {
      if (!frame || frame.nextElementSibling !== el) {
        frame = document.createElement('div');
        frame.className = 'ml-chunk-mark';
        el.before(frame);
      }
      frame.append(el);
    }
    const first = host.stage.querySelector<HTMLElement>('.fp-docx .ml-chunk-mark')!;
    first.insertAdjacentHTML('beforeend', `<span class="ds-badge ds-badge--blue fp-mark__badge">Đoạn ${chunk.index + 1}</span>`);
    scroller.scrollTop += first.getBoundingClientRect().top - scroller.getBoundingClientRect().top - scroller.clientHeight / 4;
  }

  return { select };
}
