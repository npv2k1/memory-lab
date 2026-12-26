/** Text helpers of the Hỏi screen. Everything that returns HTML escapes its input. */
import { esc } from '../core/dom';
import { daysAgo, formatDate, formatTime, toDate } from '../core/format';

const EXCERPT_LENGTH = 300;

/** Words of the query that are worth marking, longest first. */
function terms(query: string): string[] {
  const words = query.normalize('NFC').toLowerCase().split(/[^\p{L}\p{N}]+/u).filter((word) => word.length >= 2);
  return Array.from(new Set(words)).sort((a, b) => b.length - a.length);
}

function matcher(query: string): RegExp | null {
  const list = terms(query);
  // Look-arounds instead of \b, which does not know Vietnamese letters.
  return list.length ? new RegExp(`(?<![\\p{L}\\p{N}])(?:${list.join('|')})(?![\\p{L}\\p{N}])`, 'giu') : null;
}

/** Escaped text with the query words marked; words next to each other share one mark. */
export function highlight(text: string, query: string): string {
  const source = text.normalize('NFC');
  const re = matcher(query);
  if (!re) return esc(source);
  const ranges: [number, number][] = [];
  for (const match of source.matchAll(re)) {
    const start = match.index;
    const end = start + match[0].length;
    const last = ranges[ranges.length - 1];
    if (last && /^[ \t]*$/.test(source.slice(last[1], start))) last[1] = end;
    else ranges.push([start, end]);
  }
  let html = '';
  let at = 0;
  for (const [start, end] of ranges) {
    html += `${esc(source.slice(at, start))}<mark class="ml-hit">${esc(source.slice(start, end))}</mark>`;
    at = end;
  }
  return html + esc(source.slice(at));
}

/** One line of the passage around the first matched word. */
export function excerpt(text: string, query: string): string {
  const plain = text.normalize('NFC').replace(/^#{1,6}\s+/gm, '').replace(/\s+/g, ' ').trim();
  const first = matcher(query)?.exec(plain)?.index ?? 0;
  const start = first > 180 ? plain.lastIndexOf(' ', first - 80) + 1 : 0;
  const end = start + EXCERPT_LENGTH;
  return `${start ? '…' : ''}${plain.slice(start, end).trim()}${end < plain.length ? '…' : ''}`;
}

/** A passage for reading: Markdown headings become headings, blank lines separate paragraphs. */
export function passageHtml(text: string, query: string, code: boolean): string {
  if (code) return `<pre class="ask-code ml-code">${highlight(text, query)}</pre>`;
  return text
    .split(/\n{2,}|\n(?=#{1,6}\s)/)
    .flatMap((block) => {
      const heading = block.match(/^#{1,6}\s+(.*)(?:\n([\s\S]*))?$/);
      if (!heading) return block.trim() ? [`<p class="ask-para">${highlight(block.trim(), query)}</p>`] : [];
      const rest = heading[2]?.trim();
      return [
        `<h3 class="ds-text-title-2-em">${highlight(heading[1], query)}</h3>`,
        ...(rest ? [`<p class="ask-para">${highlight(rest, query)}</p>`] : []),
      ];
    })
    .join('');
}

/** "08:06 hôm nay", "08:06 hôm qua", "08:06 12/11/2026". */
export function memoryTime(timestamp: string): string {
  const date = toDate(timestamp);
  if (Number.isNaN(date.getTime())) return timestamp;
  const days = daysAgo(date);
  const day = days <= 0 ? 'hôm nay' : days === 1 ? 'hôm qua' : formatDate(date);
  return `${formatTime(date)} ${day}`;
}

/** Shorten a long name in the middle, so its end (the extension) stays readable. */
export function shorten(name: string, max = 44): string {
  return name.length > max ? `${name.slice(0, max - 16)}…${name.slice(-14)}` : name;
}

/** Only addresses a browser may safely follow from data. */
export function isWebAddress(uri: string | null | undefined): uri is string {
  return /^https?:\/\//i.test(uri ?? '');
}
