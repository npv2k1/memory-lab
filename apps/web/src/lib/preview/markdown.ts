/**
 * Markdown to HTML. The text is escaped before any tag is added, raw HTML is never passed through and links are
 * limited to http, https and mailto. Each block carries the source lines it came from (data-from, data-to).
 */
import { esc } from '../core/dom';

const FENCE = /^\s{0,3}(```+|~~~+)/;
const HEADING = /^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$/;
const ITEM = /^(\s*)([-*+]|\d{1,9}[.)])\s+(.*)$/;
const RULE = /^\s{0,3}([-*_])(\s*\1){2,}\s*$/;
const QUOTE = /^\s{0,3}>\s?/;
const TABLE_RULE = /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$/;

function inline(source: string): string {
  const kept: string[] = [];
  const keep = (html: string) => `\u0000${kept.push(html) - 1}\u0000`;
  let out = esc(source)
    .replace(/(`+)([\s\S]*?)\1/g, (_, _tick, code) => keep(`<code>${code}</code>`))
    // Images are not fetched: a document must not make the reader's browser call somewhere.
    .replace(/!?\[([^\]]*)\]\(\s*([^()\s]*(?:\([^()\s]*\)[^()\s]*)*)(?:\s+&quot;.*?&quot;)?\s*\)/g, (_, label, url) => {
      if (!/^(https?:|mailto:)/i.test(url)) return label;
      return keep(`<a href="${url}" target="_blank" rel="noopener noreferrer">${label || url}</a>`);
    })
    .replace(/\*\*(?=\S)([\s\S]*?\S)\*\*|(?<![\p{L}\p{N}_])__(?=\S)([\s\S]*?\S)__(?![\p{L}\p{N}_])/gu, (_, a, b) => `<strong>${a ?? b}</strong>`) // not inside snake__case
    .replace(/\*(?=\S)([^*]*?\S)\*/g, '<em>$1</em>')
    .replace(/~~(?=\S)([\s\S]*?\S)~~/g, '<del>$1</del>');
  // A kept link label may itself hold a kept code span.
  for (let pass = 0; pass < 2; pass++) out = out.replace(/\u0000(\d+)\u0000/g, (_, i) => kept[Number(i)]);
  return out;
}

const cells = (line: string) => line.trim().replace(/^\||\|$/g, '').split('|').map((cell) => cell.trim());

/** `first` is the source line number of lines[0], counting from 1. `depth` stops hostile nesting. */
function blocks(lines: string[], first: number, depth: number): string {
  const out: string[] = [];
  let i = 0;
  const at = (from: number, to: number) => `data-from="${first + from}" data-to="${first + to}"`;
  const startsBlock = (line: string) => FENCE.test(line) || HEADING.test(line) || ITEM.test(line) || RULE.test(line) || QUOTE.test(line);

  while (i < lines.length) {
    const line = lines[i];
    const start = i;
    if (!line.trim()) {
      i++;
      continue;
    }
    const fence = line.match(FENCE);
    if (fence) {
      const code: string[] = [];
      for (i++; i < lines.length && !lines[i].trim().startsWith(fence[1]); i++) code.push(lines[i]);
      i++;
      out.push(`<pre ${at(start, Math.min(i, lines.length) - 1)}><code>${esc(code.join('\n'))}</code></pre>`);
      continue;
    }
    const heading = line.match(HEADING);
    if (heading) {
      const level = heading[1].length;
      out.push(`<h${level} ${at(i, i)}>${inline(heading[2])}</h${level}>`);
      i++;
      continue;
    }
    if (RULE.test(line)) {
      out.push(`<hr ${at(i, i)}>`);
      i++;
      continue;
    }
    if (QUOTE.test(line) && depth < 6) {
      while (i < lines.length && QUOTE.test(lines[i])) i++;
      const inner = lines.slice(start, i).map((l) => l.replace(QUOTE, ''));
      out.push(`<blockquote ${at(start, i - 1)}>${blocks(inner, first + start, depth + 1)}</blockquote>`);
      continue;
    }
    if (line.includes('|') && i + 1 < lines.length && TABLE_RULE.test(lines[i + 1]) && lines[i + 1].includes('-')) {
      for (i += 2; i < lines.length && lines[i].includes('|') && lines[i].trim(); i++);
      const head = cells(line).map((c) => `<th scope="col">${inline(c)}</th>`).join('');
      const body = lines.slice(start + 2, i).map((l) => `<tr>${cells(l).map((c) => `<td>${inline(c)}</td>`).join('')}</tr>`).join('');
      out.push(`<div class="fp-md__table" ${at(start, i - 1)}><table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table></div>`);
      continue;
    }
    const item = line.match(ITEM);
    if (item) {
      const indent = item[1].length;
      const tag = /\d/.test(item[2]) ? 'ol' : 'ul';
      const items: string[] = [];
      while (i < lines.length) {
        const next = lines[i].match(ITEM);
        if (!next || next[1].length !== indent || /\d/.test(next[2]) !== (tag === 'ol')) break;
        const from = i++;
        // Lines indented further, and blank lines between them, belong to this item.
        while (i < lines.length && (/^\s/.test(lines[i]) ? lines[i].search(/\S/) > indent || !lines[i].trim() : false)) i++;
        const rest = lines.slice(from + 1, i);
        const cut = Math.min(...rest.filter((l) => l.trim()).map((l) => l.search(/\S/)));
        const nested = rest.length && depth < 6 ? blocks(rest.map((l) => l.slice(cut)), first + from + 1, depth + 1) : esc(rest.join('\n'));
        items.push(`<li ${at(from, i - 1)}>${inline(next[3])}${nested}</li>`);
        while (i < lines.length && !lines[i].trim() && ITEM.test(lines[i + 1] ?? '')) i++;
      }
      out.push(`<${tag}${tag === 'ol' ? ` start="${parseInt(item[2], 10)}"` : ''}>${items.join('')}</${tag}>`);
      continue;
    }
    for (i++; i < lines.length && lines[i].trim() && !startsBlock(lines[i]); i++);
    out.push(`<p ${at(start, i - 1)}>${lines.slice(start, i).map((l) => inline(l.trim())).join(' ')}</p>`);
  }
  return out.join('');
}

export function renderMarkdown(source: string): string {
  return blocks(source.replace(/\u0000/g, '').split(/\r\n?|\n/), 1, 0);
}
