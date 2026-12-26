/** Code, plain text and Markdown: line numbers, chunk boundaries, and the diff between two versions. */
import { $, esc } from '../core/dom';
import { formatNumber } from '../core/format';
import { driveApi, type Diff } from '../core/types';
import { createSegmented } from '../ui/segmented';
import { errorState, skeleton } from '../ui/states';
import { createSwitch } from '../ui/switch';
import { toast } from '../ui/toast';
import { fold } from './match';
import { renderMarkdown } from './markdown';
import { highlightLines } from './syntax';
import type { Chunk, Host, PreviewOf, Viewer } from './types';

const MAX_LINES = 20_000; // more rows than this make the page crawl

// Remembered while the app is open.
let boundaries = true;
let wrap = false;

type Span = { chunk: Chunk; from: number; to: number }; // source lines, counting from 1

/** The source lines of each chunk: given by the code chunker, otherwise found by its first and last line. */
function chunkSpans(chunks: Chunk[], lines: string[]): Span[] {
  const folded = lines.map((line) => fold(line).text);
  let cursor = 0;
  const seek = (needle: string, after: number) => {
    for (let i = after; i < folded.length; i++) {
      if (!folded[i]) continue;
      if (needle.startsWith(folded[i].slice(0, 60)) || folded[i].includes(needle.slice(0, 60))) return i;
    }
    return -1;
  };
  return chunks.flatMap((chunk) => {
    const own = chunk.text.replace(/\n+$/, '').split('\n');
    if (chunk.line_start != null) {
      return chunk.line_start <= lines.length ? [{ chunk, from: chunk.line_start, to: Math.min(lines.length, chunk.line_start + own.length - 1) }] : [];
    }
    const parts = own.map((line) => fold(line).text).filter(Boolean);
    if (!parts.length) return [];
    let from = seek(parts[0], cursor);
    if (from < 0) from = seek(parts[0], 0); // overlapping chunks start before the previous one ends
    if (from < 0) return [];
    cursor = from + 1;
    const last = parts.length > 1 ? seek(parts[parts.length - 1], from + 1) : from;
    return [{ chunk, from: from + 1, to: (last < 0 ? from : last) + 1 }];
  });
}

function tagText(span: Span, only: boolean, lineCount: number): string {
  const whole = only && span.from === 1 && span.to >= lineCount;
  return `Đoạn ${span.chunk.index + 1} · dòng ${span.from}–${span.to}${whole ? ' · cả tệp là một đoạn' : ''}`;
}

export function textViewer(host: Host, preview: PreviewOf<'text'>): Viewer {
  let dead = false;
  let chunks: Chunk[] = [];
  let spans: Span[] = [];
  let selected: Chunk | null = null;
  let mode: 'read' | 'source' = preview.markdown ? 'read' : 'source';
  let diffSeq = 0;
  let comparing = false;

  const source = preview.text.replace(/\r\n?/g, '\n').replace(/\n$/, '');
  const lines = source.split('\n');
  const shown = Math.min(lines.length, MAX_LINES);
  const cut = preview.truncated || lines.length > MAX_LINES;

  const language = preview.language ? preview.language[0].toUpperCase() + preview.language.slice(1) : '';
  host.meta([language, `${formatNumber(preview.line_count)} dòng`].filter(Boolean));

  host.stage.innerHTML = `<div class="fp-scroll fp-text" tabindex="0" role="region" aria-label="Nội dung tệp">
    <div class="fp-text__doc"></div></div>`;
  const scroller = host.stage.querySelector<HTMLElement>('.fp-text')!;
  const doc = host.stage.querySelector<HTMLElement>('.fp-text__doc')!;

  // ---------- Top bar ----------
  host.actions.innerHTML = `
    <span class="fp-boundaries ds-switch-row" hidden><span class="ds-text-callout" aria-hidden="true">Hiện ranh giới đoạn</span></span>
    <button type="button" class="ds-btn ds-btn--secondary ds-btn--sm" id="fp-wrap" aria-pressed="${wrap}">Ngắt dòng</button>
    <button type="button" class="ds-btn ds-btn--secondary ds-btn--sm" id="fp-copy">Sao chép</button>`;
  const boundaryRow = host.actions.querySelector<HTMLElement>('.fp-boundaries')!;
  boundaryRow.prepend(
    createSwitch({
      label: 'Hiện ranh giới đoạn',
      checked: boundaries,
      onChange: (on) => {
        boundaries = on;
        draw();
      },
    }).el,
  );
  $('fp-wrap').addEventListener('click', (ev) => {
    wrap = !wrap;
    (ev.currentTarget as HTMLElement).setAttribute('aria-pressed', String(wrap));
    scroller.classList.toggle('is-wrapped', wrap);
  });
  $('fp-copy').addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(preview.text);
      toast(preview.truncated ? 'Đã sao chép phần đang xem (tệp bị cắt bớt)' : 'Đã sao chép nội dung', 'ok');
    } catch (err) {
      toast(`Không sao chép được: ${(err as Error).message}`, 'err');
    }
  });
  scroller.classList.toggle('is-wrapped', wrap);

  const modes = preview.markdown
    ? createSegmented({
        label: 'Cách hiển thị',
        options: [{ value: 'read', label: 'Xem' }, { value: 'source', label: 'Mã nguồn' }],
        value: mode,
        onChange: (value) => {
          mode = value;
          draw();
          reveal();
        },
      })
    : null;
  if (modes) host.tools.append(modes.el);

  // ---------- Content ----------
  const notice = () =>
    cut ? `<p class="fp-note" role="status">Tệp dài: chỉ hiện phần đầu (${formatNumber(shown)} dòng). Tải xuống để xem đầy đủ.</p>` : '';

  function codeHtml(): string {
    const coloured = highlightLines(lines.slice(0, shown).join('\n'), preview.language);
    const whole = boundaries && spans.length === 1 && spans[0].from === 1 && spans[0].to >= shown;
    const rows: string[] = [];
    const top = boundaries && spans.length === 1;
    for (let n = 1; n <= shown; n++) {
      if (boundaries && !top) {
        for (const span of spans) if (span.from === n) rows.push(`<div class="fp-tag"><span class="ds-badge ds-badge--blue">${esc(tagText(span, false, lines.length))}</span></div>`);
      }
      const inSelected = selected && spans.some((s) => s.chunk === selected && n >= s.from && n <= s.to);
      const inChunk = boundaries && spans.some((s) => n >= s.from && n <= s.to);
      // With one chunk covering everything, the frame says it; tinting every line would say nothing.
      const cls = `${inChunk && !whole ? ' is-chunk' : ''}${inSelected && !whole ? ' is-selected' : ''}`;
      rows.push(`<div class="fp-line${cls}" data-n="${n}"><span class="fp-ln" aria-hidden="true">${n}</span><span class="fp-lc">${coloured[n - 1] || ' '}</span></div>`);
    }
    const badge = top ? `<div class="ds-badge ds-badge--blue fp-text__badge">${esc(tagText(spans[0], true, lines.length))}</div>` : '';
    return `${badge}<div class="ml-group ml-code fp-code${whole ? ' is-framed' : ''}" style="--fp-gutter:${String(shown).length}ch">${rows.join('')}</div>`;
  }

  function markdownHtml(): string {
    return `<article class="ml-group fp-md">${renderMarkdown(lines.slice(0, shown).join('\n'))}</article>`;
  }

  /** Tint the selected chunk's blocks and label where chunks start in the rendered Markdown. */
  function markBlocks() {
    const all = [...doc.querySelectorAll<HTMLElement>('.fp-md [data-from]')];
    const range = (el: HTMLElement) => [Number(el.dataset.from), Number(el.dataset.to)];
    for (const span of spans) {
      // Innermost blocks only, so a list is not tinted twice.
      const inside = all.filter((el) => {
        const [from, to] = range(el);
        return to >= span.from && from <= span.to && !el.querySelector('[data-from]');
      });
      if (span.chunk === selected) inside.forEach((el) => el.classList.add('is-selected'));
      if (!boundaries || !inside.length) continue;
      // A label for the first item of a list goes above the list, not inside its indent.
      let anchor = inside[0];
      while (anchor.parentElement!.matches('ul, ol, blockquote') && anchor === anchor.parentElement!.firstElementChild) anchor = anchor.parentElement!;
      const tag = document.createElement(anchor.tagName === 'LI' ? 'li' : 'div');
      tag.className = 'fp-tag';
      tag.innerHTML = `<span class="ds-badge ds-badge--blue">${esc(tagText(span, spans.length === 1, lines.length))}</span>`;
      anchor.before(tag);
    }
  }

  function draw() {
    if (comparing) return;
    spans = chunkSpans(chunks, lines.slice(0, shown));
    doc.innerHTML = notice() + (mode === 'read' ? markdownHtml() : codeHtml());
    if (mode === 'read') markBlocks();
    boundaryRow.hidden = !spans.length;
  }

  function reveal() {
    if (!selected) return;
    const target = doc.querySelector<HTMLElement>('.is-selected') ?? doc.querySelector<HTMLElement>('.fp-code.is-framed');
    if (!target) return;
    const offset = target.getBoundingClientRect().top - scroller.getBoundingClientRect().top;
    scroller.scrollTop += offset - Math.max(24, (scroller.clientHeight - target.offsetHeight) / 3);
  }

  draw();

  return {
    setChunks(next) {
      chunks = next;
      draw();
    },
    select(chunk) {
      selected = chunk;
      if (comparing) {
        if (!chunk) return;
        diffSeq++; // choosing a chunk leaves the comparison
        comparing = false;
      }
      draw();
      reveal();
      if (chunk && !spans.some((s) => s.chunk === chunk)) toast(`Không định vị được đoạn ${chunk.index + 1} trong phần đang xem`);
    },
    destroy() {
      dead = true;
    },
    /** Show the lines that changed between two versions, until closed. */
    async compare(from, to) {
      const seq = ++diffSeq;
      comparing = true;
      doc.innerHTML = skeleton(5);
      scroller.scrollTop = 0;
      const close = () => {
        diffSeq++;
        comparing = false;
        draw();
      };
      try {
        const diff = await driveApi.diff(host.file.id, from.version, to.version);
        if (dead || seq !== diffSeq) return;
        doc.innerHTML = diffHtml(diff, from.number, to.number);
      } catch (err) {
        if (dead || seq !== diffSeq) return;
        doc.innerHTML = `${errorState('Không so sánh được hai phiên bản', err)}<button type="button" class="ds-btn ds-btn--secondary ds-btn--sm" data-close-diff>Đóng so sánh</button>`;
      }
      doc.querySelector('[data-close-diff]')?.addEventListener('click', close);
    },
  };
}

function diffHtml(diff: Diff, from: number, to: number): string {
  const added = diff.rows.filter((r) => r.type === 'add').length;
  const removed = diff.rows.filter((r) => r.type === 'del').length;
  const digits = String(Math.max(1, ...diff.rows.map((r) => Math.max(r.a ?? 0, r.b ?? 0)))).length;
  const signs = { add: '+', del: '−', same: ' ', skip: ' ' };
  const names = { add: 'Thêm', del: 'Bớt', same: '', skip: '' };
  const rows = diff.rows.map((row) => {
    if (row.type === 'skip') return `<div class="fp-diff__skip">${esc(row.text)}</div>`;
    return `<div class="fp-line fp-line--diff is-${row.type}">
      <span class="fp-ln" aria-hidden="true">${row.a ?? ''}</span><span class="fp-ln" aria-hidden="true">${row.b ?? ''}</span>
      <span class="fp-sign" aria-label="${names[row.type]}">${signs[row.type]}</span><span class="fp-lc">${esc(row.text) || ' '}</span></div>`;
  });
  const summary = added || removed ? `${added} dòng thêm · ${removed} dòng bớt` : 'Nội dung hai phiên bản giống nhau';
  return `<div class="fp-diff__head">
      <span class="ds-badge ds-badge--blue">So sánh phiên bản ${from} → ${to}</span>
      <span class="ds-text-callout ds-fg-secondary">${summary}</span>
      <button type="button" class="ds-btn ds-btn--secondary ds-btn--sm" data-close-diff>Đóng so sánh</button>
    </div>
    ${diff.truncated ? '<p class="fp-note" role="status">Tệp quá dài nên chỉ so sánh một phần.</p>' : ''}
    <div class="ml-group ml-code fp-code" style="--fp-gutter:${digits}ch">${rows.join('')}</div>`;
}
