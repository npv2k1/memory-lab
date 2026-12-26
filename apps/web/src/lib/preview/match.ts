/** Find a chunk in displayed text, whatever the whitespace, punctuation and Markdown marks do. */

export type Folded = { text: string; from: number[]; to: number[] }; // from/to: offsets in the source string

const CLUSTER = /\P{M}\p{M}*/gu; // a letter with its combining marks, so decomposed Vietnamese composes
const KEPT = /[\p{L}\p{N}]/u;

/** Only lower-case letters and digits, each one remembering where it came from. */
export function fold(source: string): Folded {
  const folded: Folded = { text: '', from: [], to: [] };
  for (const match of source.matchAll(CLUSTER)) {
    for (const char of match[0].normalize('NFKC').toLowerCase()) {
      if (!KEPT.test(char)) continue;
      // One entry per UTF-16 unit, or astral letters would shift every later offset.
      for (let unit = 0; unit < char.length; unit++) {
        folded.from.push(match.index);
        folded.to.push(match.index + match[0].length);
      }
      folded.text += char;
    }
  }
  return folded;
}

const SEED = 24;
const STEP = 8;

/**
 * Ranges of `haystack` (both folded) covered by runs shared with `needle`. Empty when too little of it is there
 * to be the same passage.
 */
export function sharedRuns(haystack: string, needle: string): [number, number][] {
  if (!needle) return [];
  if (needle.length <= SEED) {
    const at = haystack.indexOf(needle);
    return at < 0 ? [] : [[at, at + needle.length]];
  }
  const runs: [number, number][] = [];
  let found = 0;
  for (let i = 0; i + SEED <= needle.length; ) {
    let at = haystack.indexOf(needle.slice(i, i + SEED));
    if (at < 0) {
      i += STEP;
      continue;
    }
    let start = i;
    while (start > 0 && at > 0 && needle[start - 1] === haystack[at - 1]) {
      start--;
      at--;
    }
    let length = i - start + SEED;
    while (start + length < needle.length && needle[start + length] === haystack[at + length]) length++;
    runs.push([at, at + length]);
    found += length;
    i = start + length;
  }
  return found >= Math.min(40, needle.length * 0.3) ? runs : [];
}
