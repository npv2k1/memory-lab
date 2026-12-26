/** Light colouring of comments, strings and keywords. One escaped HTML string per line. */
import { esc } from '../core/dom';

type Family = { comment: string; string: string; keywords: Set<string> };

const words = (list: string) => new Set(list.split(' '));
const QUOTED = String.raw`"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'`;
const BLOCK = String.raw`\/\*[\s\S]*?(?:\*\/|$)`;
const SLASH = String.raw`\/\/[^\n]*|${BLOCK}`;
const HASH = String.raw`#[^\n]*`;
const BACKTICK = String.raw`\`(?:\\.|[^\`\\])*(?:\`|$)`;

const C_WORDS =
  'abstract as async await bool boolean break byte case catch char class const continue default defer delete do double else enum export extends false final finally float fn for from func function go goto if impl implements import in instanceof int interface internal let long match mod mut namespace new nil null override package private protected pub public readonly return self short static struct super switch synchronized this throw throws trait true try type typeof union use val var void volatile where while with yield';

const families: Record<string, Family> = {
  python: {
    comment: HASH,
    string: String.raw`"""[\s\S]*?(?:"""|$)|'''[\s\S]*?(?:'''|$)|${QUOTED}`,
    keywords: words('False None True and as assert async await break class continue def del elif else except finally for from global if import in is lambda nonlocal not or pass raise return try while with yield'),
  },
  hash: {
    comment: HASH,
    string: QUOTED,
    keywords: words('case do done elif else esac fi for function if in then until while def end class module require return true false null local export set'),
  },
  c: { comment: SLASH, string: `${QUOTED}|${BACKTICK}`, keywords: words(C_WORDS) },
  // A lone quote starts a lifetime in Rust, not a string.
  rust: { comment: SLASH, string: String.raw`"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\\n])'`, keywords: words(C_WORDS) },
  css: { comment: BLOCK, string: QUOTED, keywords: new Set() },
  sql: {
    comment: String.raw`--[^\n]*|${BLOCK}`,
    string: String.raw`'(?:''|[^'])*'`,
    keywords: words('add all alter and as asc begin between by case column commit create delete desc distinct drop else end exists foreign from full group having in index inner insert into is join key left like limit not null offset on or order outer primary references returning right rollback select set table then union unique update values view when where with'),
  },
  lua: {
    comment: String.raw`--[^\n]*`,
    string: QUOTED,
    keywords: words('and break do else elseif end false for function goto if in local nil not or repeat return then true until while'),
  },
  data: { comment: String.raw`(?!)`, string: QUOTED, keywords: words('true false null') },
};

const LANGUAGES: Record<string, keyof typeof families> = {
  python: 'python', ruby: 'hash', sh: 'hash', yaml: 'hash', toml: 'hash', ini: 'hash', dockerfile: 'hash', makefile: 'hash',
  r: 'hash', perl: 'hash', hcl: 'hash', powershell: 'hash',
  javascript: 'c', typescript: 'c', go: 'c', java: 'c', kotlin: 'c', swift: 'c', c: 'c', cpp: 'c', csharp: 'c', php: 'c',
  scala: 'c', dart: 'c', protobuf: 'c', scss: 'c', less: 'c', rust: 'rust', css: 'css', sql: 'sql', lua: 'lua', json: 'data',
};

const COLOUR_LIMIT = 200_000; // characters; larger files are shown plain

export function highlightLines(code: string, language: string | null): string[] {
  const family = language ? families[LANGUAGES[language]] : undefined;
  if (!family || code.length > COLOUR_LIMIT) return code.split('\n').map(esc);

  const lines: string[] = [''];
  const push = (text: string, cls: string) => {
    text.split('\n').forEach((part, i) => {
      if (i) lines.push('');
      if (part) lines[lines.length - 1] += cls ? `<span class="${cls}">${esc(part)}</span>` : esc(part);
    });
  };
  const token = new RegExp(`(${family.comment})|(${family.string})|([A-Za-z_][A-Za-z0-9_]*)`, family === families.sql ? 'gi' : 'g');
  let at = 0;
  for (const match of code.matchAll(token)) {
    const [text, comment, string, word] = match;
    const keyword = word && family.keywords.has(family === families.sql ? word.toLowerCase() : word);
    if (!comment && !string && !keyword) continue;
    push(code.slice(at, match.index), '');
    push(text, keyword ? 'fp-k' : 'fp-c');
    at = match.index + text.length;
  }
  push(code.slice(at), '');
  return lines;
}
