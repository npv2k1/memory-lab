/** HTML of the document detail: the path into knowledge, run facts, side lists and chunks. */
import { sourceHref } from '../core/api';
import { esc } from '../core/dom';
import { formatBytes, formatDateTime, formatNumber } from '../core/format';
import { links } from '../core/router';
import type { DriveFileDetail, SearchState } from '../core/types';

export type Entity = { id: string; name: string; type: string };
export type Chunk = {
  id: string;
  index: number;
  text: string;
  heading: string;
  page: number | null;
  line_start?: number | null;
  element_type?: string;
  symbol?: string | null;
  token_count?: number | null;
  entities: Entity[];
};
export type Run = {
  pipeline_run_id: string;
  status: string;
  progress?: number;
  stages?: Record<string, string>;
  stage_details?: Record<string, Record<string, number>>;
  config?: Record<string, unknown>;
  chunk_count?: number;
  started_at?: string;
  completed_at?: string;
  updated_at?: string | null;
  error_message?: string | null;
  dense_status?: string;
  sparse_status?: string;
  dense_error?: string;
  graph_error?: string;
  storage_error?: string;
  reused_vectors?: number;
};
export type Detail = {
  document: {
    id: string;
    version: string;
    filename: string;
    extension: string;
    mime_type: string;
    size_bytes: number;
    content_hash: string;
    bank_id: string;
    tags: string[];
    source_uri: string | null;
  };
  latest_run: Run | null;
  toc: { heading: string; chunk_index: number }[];
  chunks: Chunk[];
  top_entities: (Entity & { mentions: number })[];
  topics: string[];
};
export type Enriched = {
  entities: { name: string; normalized_name: string }[];
  relations: { subject: string; predicate: string; object: string }[];
};

const SHOWN_ENTITIES = 5;
const SHOWN_RELATIONS = 8;
const SHOWN_SHARED = 5;
const COOCCURRENCE = 'co_occurs_with';
/** The Vietnamese labels Tri thức shows (PREDICATE_LABELS_VI of the server's extractor). */
const PREDICATES: Record<string, string> = {
  reports_to: 'báo cáo cho',
  manages: 'quản lý',
  works_at: 'làm việc tại',
  works_on: 'tham gia',
  deployed_on: 'triển khai trên',
  prefers: 'ưa thích',
  uses: 'sử dụng',
  depends_on: 'phụ thuộc',
  integrates_with: 'tích hợp với',
  stores: 'lưu trữ',
  created: 'xây dựng',
  is_a: 'là một',
  belongs_to: 'thuộc về',
};
const HEADING = /^\s*#{1,6}\s+(.+?)\s*#*$/;

const badge = (tone: string, text: string, pill = false) =>
  `<span class="ds-badge ds-badge--${tone}${pill ? ' ds-badge--pill' : ''}">${esc(text)}</span>`;

const muted = (text: string) => `<p class="ds-text-callout ds-fg-secondary dd-muted">${esc(text)}</p>`;

export const STATE_BADGES: Record<SearchState, [string, string]> = {
  searchable: ['green', 'Sẵn sàng'],
  processing: ['blue', 'Đang xử lý'],
  failed: ['red', 'Lỗi'],
  not_indexed: ['neutral', 'Chưa xử lý'],
  excluded: ['neutral', 'Tắt tìm kiếm'],
  storage_only: ['neutral', 'Chỉ lưu trữ'],
};

export function crumbs(file: DriveFileDetail): string {
  const chevron =
    '<svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" class="ds-fg-tertiary" aria-hidden="true"><polyline points="9 18 15 12 9 6"/></svg>';
  const folders = file.path.map((f) => `<a class="dd-crumb" href="${esc(links.folder(f.id))}" title="${esc(f.name)}">${esc(f.name)}</a>`);
  return [
    `<a href="${links.drive()}">Tệp</a>`,
    ...folders,
    `<span class="dd-crumb ds-fg-secondary" aria-current="page" title="${esc(file.filename)}">${esc(file.filename)}</span>`,
  ].join(chevron);
}

export function headerMeta(file: DriveFileDetail, detail: Detail, state: SearchState): string {
  const doc = detail.document;
  const number = file.versions.find((v) => v.version === doc.version)?.number;
  const facts = [
    `${formatNumber(detail.chunks.length)} đoạn`,
    formatBytes(doc.size_bytes),
    ...(number ? [`phiên bản ${number}`] : []),
  ];
  const [tone, label] = STATE_BADGES[state];
  return [
    `<span class="ds-text-callout ds-fg-secondary">${esc(facts.join(' · '))}</span>`,
    badge(tone, label, true),
    badge('neutral', doc.bank_id),
    ...doc.tags.map((t) => badge('neutral', `#${t}`)),
  ].join('');
}

const READERS: Record<string, string> = { md: 'Markdown', pdf: 'PDF', docx: 'DOCX', txt: 'text', html: 'HTML' };

function stageTone(run: Run | null, ...names: string[]): string {
  const states = names.map((name) => run?.stages?.[name] ?? (run?.status === 'completed' ? 'completed' : 'pending'));
  if (states.includes('failed')) return 'red';
  if (states.includes('running')) return 'blue';
  return states.every((s) => s === 'completed') ? 'green' : 'neutral';
}

/** "Lưu trong Tệp > Đọc > Chia đoạn > Metadata > Thực thể > Tìm được", coloured by the run's stages. */
export function knowledgePath(detail: Detail, enriched: Enriched | null, state: SearchState): string {
  const run = detail.latest_run;
  const ext = detail.document.extension;
  const count = run?.status === 'completed' ? detail.chunks.length : (run?.chunk_count ?? 0);
  const skipped = run?.stages?.enrich === 'skipped';
  const steps: [string, string][] = [
    ['green', 'Lưu trong Tệp'],
    [stageTone(run, 'parse', 'normalize'), `Đọc ${READERS[ext] ?? ext.toUpperCase()}`],
    [stageTone(run, 'chunk'), count ? `Chia ${formatNumber(count)} đoạn` : 'Chia đoạn'],
    skipped ? ['neutral', 'Trích thực thể: tắt'] : [stageTone(run, 'enrich'), 'Metadata: mục lục, chủ đề, nhãn'],
    ...(enriched
      ? [['green', `${formatNumber(enriched.entities.length)} thực thể, ${formatNumber(splitRelations(enriched).stated.length)} quan hệ`] as [string, string]]
      : []),
    state === 'searchable' ? ['blue', 'Tìm được'] : ['neutral', state === 'excluded' ? 'Tắt tìm kiếm' : 'Chưa tìm được'],
  ];
  if (state === 'processing') steps.push(['blue', `${Math.round(run?.progress ?? 0)}%`]);
  return `<span class="ds-text-callout-em ds-fg-secondary">Đường đi vào tri thức</span>${steps
    .map(([tone, text]) => badge(tone, text))
    .join('<span class="ds-fg-tertiary" aria-hidden="true">›</span>')}`;
}

const STAGES: [string, string][] = [
  ['parse', 'Đọc'],
  ['normalize', 'Chuẩn hoá'],
  ['chunk', 'Chia đoạn'],
  ['enrich', 'Trích thực thể'],
  ['index', 'Lập chỉ mục'],
];
const STAGE_STATES: Record<string, [string, string]> = {
  completed: ['green', 'Xong'],
  running: ['blue', 'Đang chạy'],
  failed: ['red', 'Lỗi'],
  skipped: ['neutral', 'Bỏ qua'],
  pending: ['neutral', 'Chờ'],
};
const COUNTS: Record<string, string> = {
  block_count: 'khối',
  chunk_count: 'đoạn',
  entity_count: 'thực thể',
  relation_count: 'liên kết',
  temporal_count: 'mốc thời gian',
};
const CONFIG: [string, string][] = [
  ['parser', 'Trình đọc'],
  ['chunker', 'Cách chia đoạn'],
  ['size_unit', 'Đơn vị'],
  ['chunk_size', 'Kích thước đoạn'],
  ['overlap', 'Chồng lấp'],
  ['parser_version', 'Phiên bản trình đọc'],
];

function duration(run: Run): string {
  if (!run.started_at || !run.completed_at) return '';
  const seconds = (Date.parse(run.completed_at) - Date.parse(run.started_at)) / 1000;
  if (!(seconds >= 0)) return '';
  if (seconds < 1) return 'dưới 1 giây';
  return seconds < 60 ? `${formatNumber(seconds)} giây` : `${Math.floor(seconds / 60)} phút ${Math.round(seconds % 60)} giây`;
}

export function runDetails(run: Run): string {
  const stages = STAGES.map(([key, label]) => {
    const [tone, text] = STAGE_STATES[run.stages?.[key] ?? 'pending'] ?? STAGE_STATES.pending;
    const counts = Object.entries(run.stage_details?.[key] ?? {})
      .filter(([name]) => COUNTS[name])
      .map(([name, value]) => `${formatNumber(value)} ${COUNTS[name]}`);
    return `<li><span class="dd-run__name">${label}</span>${badge(tone, text)}<span class="ds-fg-secondary">${esc(counts.join(' · '))}</span></li>`;
  }).join('');
  const facts: [string, string][] = CONFIG.filter(([key]) => run.config?.[key] != null).map(([key, label]) => [label, String(run.config![key])]);
  if (run.started_at) facts.push(['Bắt đầu', formatDateTime(run.started_at)]);
  if (run.completed_at) facts.push(['Hoàn tất', formatDateTime(run.completed_at)]);
  if (duration(run)) facts.push(['Tổng thời gian', duration(run)]);
  if (run.reused_vectors) facts.push(['Vector dùng lại', formatNumber(run.reused_vectors)]);
  if (run.status === 'completed' && run.sparse_status === 'completed') facts.push(['Tìm theo từ khóa', 'Sẵn sàng']);
  if (run.status === 'completed' && run.dense_status === 'completed') facts.push(['Tìm theo vector', 'Sẵn sàng']);
  if (run.status === 'completed' && run.dense_status === 'unavailable') facts.push(['Tìm theo vector', 'Chưa sẵn sàng']);
  const problems = [run.error_message, run.graph_error && `Đồ thị: ${run.graph_error}`, run.storage_error && `Lưu lên S3: ${run.storage_error}`];
  return `<ul class="dd-run__stages ds-text-callout">${stages}</ul>
    <dl class="dd-run__facts ds-text-callout">${facts.map(([k, v]) => `<div><dt class="ds-fg-secondary">${k}</dt><dd>${esc(v)}</dd></div>`).join('')}</dl>
    ${run.status === 'completed' && run.dense_status === 'unavailable' ? '<p class="ds-text-callout dd-muted">Tìm kiếm từ khóa vẫn hoạt động. Kiểm tra cấu hình embedding rồi xử lý lại để bật tìm kiếm vector.</p>' : ''}
    ${problems.filter(Boolean).map((p) => `<p class="ds-text-callout dd-danger">${esc(p)}</p>`).join('')}`;
}

/** Headings written in the chunk texts; the API's `toc` (one path per chunk) when there are none. */
function outline(detail: Detail): Detail['toc'] {
  const found: Detail['toc'] = [];
  for (const chunk of detail.chunks) {
    if (chunk.element_type === 'code') continue;
    let fenced = false;
    for (const line of chunk.text.split('\n')) {
      if (line.startsWith('```')) fenced = !fenced;
      const heading = fenced ? undefined : line.match(HEADING)?.[1];
      // Overlapping chunks repeat the heading of their neighbour.
      if (heading && !found.some((f) => f.heading === heading && chunk.index - f.chunk_index <= 1)) {
        found.push({ heading, chunk_index: chunk.index });
      }
    }
  }
  return found.length ? found : detail.toc;
}

export function toc(detail: Detail): string {
  const items = outline(detail);
  if (!items.length) return muted('Tài liệu không có tiêu đề mục lục.');
  return `<div class="ml-group">${items
    .map(
      (item) => `<button type="button" class="ml-row dd-row ds-text-body" data-scroll-chunk="${item.chunk_index}">
        <span class="dd-row__name">${esc(item.heading)}</span><span class="ds-text-subhead ds-fg-secondary">#${item.chunk_index + 1}</span></button>`,
    )
    .join('')}</div>`;
}

export function topics(detail: Detail): string {
  return detail.topics.length
    ? detail.topics.map((t) => `<span class="ds-chip">${esc(t)}</span>`).join('')
    : muted('Chưa trích xuất chủ đề.');
}

export function entities(detail: Detail, enriched: Enriched | null): string {
  if (!detail.top_entities.length) return muted('Chưa có thực thể nổi bật.');
  const shown = detail.top_entities.slice(0, SHOWN_ENTITIES);
  const others = (enriched?.entities.length ?? detail.top_entities.length) - shown.length;
  const more = others > 0 ? `Xem ${formatNumber(others)} thực thể khác trong Tri thức` : 'Xem trong Tri thức';
  return `<div class="ml-group">${shown
    .map(
      (e) => `<a class="ml-row dd-row" href="${esc(links.explore('do-thi', e.id))}" title="${esc(e.name)}">
        <span class="ds-text-body dd-row__name">${esc(e.name)}</span><span class="ds-text-callout ds-fg-secondary" aria-label="${e.mentions} đoạn nhắc tới">${formatNumber(e.mentions)}</span></a>`,
    )
    .join('')}<a class="ml-row dd-row ds-text-body-medium dd-key" href="${esc(links.explore('do-thi'))}">${more}</a></div>`;
}

type Relation = Enriched['relations'][number];

/** Stated relations and mere co-occurrence, each once, keyed as Tri thức does. */
function splitRelations(enriched: Enriched): { stated: Relation[]; shared: Relation[] } {
  const stated = new Map<string, Relation>();
  const shared = new Map<string, Relation>();
  for (const r of enriched.relations) {
    if (r.subject === r.object) continue;
    if (r.predicate === COOCCURRENCE) shared.set(JSON.stringify([r.subject, r.object].sort()), r);
    else stated.set(JSON.stringify([r.subject, r.predicate, r.object]), r);
  }
  return { stated: [...stated.values()], shared: [...shared.values()] };
}

export function relations(enriched: Enriched, all: { stated: boolean; shared: boolean }): string {
  const names = new Map(enriched.entities.map((e) => [e.normalized_name, e.name]));
  const name = (key: string) => `<strong>${esc(names.get(key) ?? key)}</strong>`;
  const group = (kind: 'stated' | 'shared', found: Relation[], limit: number, noun: string) => {
    const shown = all[kind] ? found : found.slice(0, limit);
    const rows = shown.map((r) => {
      const link = kind === 'stated' ? (PREDICATES[r.predicate] ?? r.predicate.replace(/_/g, ' ')) : '·';
      return `<a class="ml-row dd-row ds-text-callout" href="${esc(links.explore('do-thi', r.subject))}">
        <span class="dd-row__name">${name(r.subject)} <span class="ds-fg-secondary">${esc(link)}</span> ${name(r.object)}</span></a>`;
    });
    const rest = found.length - shown.length;
    const more = rest > 0 ? `<button type="button" class="ml-row dd-row ds-text-body-medium dd-key" data-all-relations="${kind}">Xem thêm ${formatNumber(rest)} ${noun}</button>` : '';
    return `<div class="ml-group">${rows.join('')}${more}</div>`;
  };
  const { stated, shared } = splitRelations(enriched);
  return [
    stated.length ? group('stated', stated, SHOWN_RELATIONS, 'quan hệ') : muted('Chưa có quan hệ được nêu rõ.'),
    shared.length ? `<h3 class="ml-section-label">Liên kết cùng ngữ cảnh</h3>${group('shared', shared, SHOWN_SHARED, 'liên kết')}` : '',
  ].join('');
}

export function versions(file: DriveFileDetail, shown: string): string {
  return `<div class="ml-group">${file.versions
    .map(
      (v) => `<a class="ml-row dd-row" href="${esc(links.doc(file.id, { v: v.version }))}"${v.version === shown ? ' aria-current="true"' : ''}>
        <span class="dd-row__name"><span class="ds-text-body">Phiên bản ${v.number}${v.current ? ' · hiện tại' : ''}</span>
        <span class="ds-text-subhead ds-fg-secondary">${esc([v.created_at && formatDateTime(v.created_at), formatBytes(v.size_bytes)].filter(Boolean).join(' · '))}</span></span></a>`,
    )
    .join('')}</div>`;
}

/** Escape `text` and turn the names of its entities into links to the graph. */
function highlight(text: string, found: Entity[]): string {
  const names = found.map((e) => e.name).filter((n) => n.length > 1);
  if (!names.length) return esc(text);
  const byName = new Map(found.map((e) => [e.name.toLowerCase(), e]));
  const pattern = names
    .sort((a, b) => b.length - a.length)
    .map((n) => n.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'))
    .join('|');
  // With a capturing group, split() keeps the matches at the odd positions.
  return text
    .split(new RegExp(`(?<![\\p{L}\\p{N}_])(${pattern})(?![\\p{L}\\p{N}_])`, 'giu'))
    .map((part, i) => {
      const entity = i % 2 ? byName.get(part.toLowerCase()) : undefined;
      return entity ? `<a class="ml-hit dd-entity" href="${esc(links.explore('do-thi', entity.id))}">${esc(part)}</a>` : esc(part);
    })
    .join('');
}

/** Markdown headings become headings; the rest keeps its line breaks. */
function chunkBody(chunk: Chunk): string {
  if (chunk.element_type === 'code') return `<pre class="ml-code dd-pre">${highlight(chunk.text, chunk.entities)}</pre>`;
  const out: string[] = [];
  let lines: string[] = [];
  let fenced = false;
  const flush = () => {
    const text = lines.join('\n').trim();
    if (text) out.push(`<p class="ds-text-body-reading dd-text">${highlight(text, chunk.entities)}</p>`);
    lines = [];
  };
  for (const line of chunk.text.split('\n')) {
    if (line.startsWith('```')) fenced = !fenced;
    const heading = fenced ? null : line.match(HEADING);
    if (heading) {
      flush();
      out.push(`<h3 class="ds-text-title-2-em dd-heading">${highlight(heading[1], chunk.entities)}</h3>`);
    } else if (!line.trim() && !fenced) flush();
    else lines.push(line);
  }
  flush();
  return out.join('');
}

export function chunks(detail: Detail): string {
  const doc = detail.document;
  const paged = doc.mime_type === 'application/pdf';
  return detail.chunks
    .map((c) => {
      const marks = [
        c.symbol ? badge('neutral', c.symbol) : '',
        c.line_start != null ? badge('neutral', `Dòng ${c.line_start}`) : '',
        c.page == null
          ? ''
          : paged
            ? `<a class="ds-badge ds-badge--blue" href="${esc(sourceHref(doc.id, doc.version))}#page=${c.page}" target="_blank" rel="noopener" data-source-link>Mở trang ${c.page}</a>`
            : badge('neutral', `Trang ${c.page}`),
        `<span class="ds-badge ds-badge--neutral"${c.token_count ? ` title="${formatNumber(c.token_count)} token"` : ''}>Đoạn ${c.index + 1}</span>`,
      ];
      return `<article class="ds-card dd-chunk" id="doc-chunk-${c.index}" tabindex="-1">
        <div class="dd-chunk__head">
          <span class="ds-text-callout-em ds-fg-secondary">${esc(c.heading)}</span>
          <span class="dd-chunk__marks">${marks.join('')}</span>
        </div>
        ${chunkBody(c)}
      </article>`;
    })
    .join('');
}
