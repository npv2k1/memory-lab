/** "Tri thức": topic map, ego graph and entity table at #/tri-thuc/{chu-de|do-thi|bang}?thuc-the= */
import { ApiError, apiFetch, onIdentityChange } from '../core/api';
import { $, $input, delegate, esc } from '../core/dom';
import { formatNumber } from '../core/format';
import { links, navigate, type ExploreView, type Route } from '../core/router';
import { restoreScroll } from '../core/scroll';
import { icon } from '../ui/icons';
import { openMenu } from '../ui/menu';
import { mountPipelineBar } from '../ui/pipelineBar';
import { emptyState, errorState, skeleton } from '../ui/states';
import {
  EgoGraphRenderer,
  ENTITY_TYPES,
  isCooccurrence,
  prose,
  renderTopicTreemap,
  entityType,
  typeBadge,
  type EgoEdge,
  type EgoGraphPayload,
  type TopicCluster,
  type TopicMapPayload,
} from '../viz';

const SUBTITLES: Record<ExploreView, string> = {
  'chu-de': 'Kho tri thức đang nói về những chủ đề nào.',
  'do-thi': 'Chọn một thực thể để xem các liên kết quan trọng nhất quanh nó.',
  bang: 'Mọi thực thể trích được, kèm câu nguyên văn làm chứng cứ.',
};
// Values of data-explore-view and ids of the panels.
const PANELS: Record<ExploreView, string> = { 'chu-de': 'topics', 'do-thi': 'ego', bang: 'table' };

let activeView: ExploreView = 'chu-de';
let shownView: ExploreView | null = null; // null while the screen is hidden
let scrollPending = false;
let lastRoute: Route | null = null;

/** Call when the view's content is in the page: the scroll position is put back once per visit. */
function rendered(): void {
  if (!scrollPending) return;
  scrollPending = false;
  restoreScroll();
}

function bindSwitch(id: string, onChange: (on: boolean) => void): void {
  const el = $(id);
  el.addEventListener('click', () => {
    const on = el.getAttribute('aria-checked') !== 'true';
    el.setAttribute('aria-checked', String(on));
    onChange(on);
  });
}
const isOn = (id: string) => $(id).getAttribute('aria-checked') === 'true';

/** Retry button of an errorState inside `container`. A sign-in error has a link instead. */
const onRetry = (container: HTMLElement, retry: () => void) =>
  container.querySelector('[data-retry]')?.addEventListener('click', retry);

/** Pill button that picks an entity type ('' = all). */
function typeMenu(buttonId: string, onPick: (type: string) => void): void {
  const button = $(buttonId);
  const pick = (type: string) => () => {
    button.querySelector('[data-label]')!.textContent = `Loại: ${type ? entityType(type).label : 'Tất cả'}`;
    onPick(type);
  };
  button.addEventListener('click', () =>
    openMenu(button, [
      { label: 'Tất cả', onSelect: pick('') },
      'divider',
      ...Object.entries(ENTITY_TYPES).map(([type, { label }]) => ({ label, onSelect: pick(type) })),
    ]),
  );
}

// ---------- Source passages ----------
type Passage = { id: string; document_id: string; version: string; filename: string; entities: string[]; text: string };

const chunkIndexes = new Map<string, Promise<Map<string, number>>>();

/** chunk id -> position in the document, which is what "?doan=" of the file preview counts. */
function indexesOf(docId: string, version: string): Promise<Map<string, number>> {
  const key = `${docId}:${version}`;
  let found = chunkIndexes.get(key);
  if (!found) {
    found = apiFetch(`/documents/${encodeURIComponent(docId)}/versions/${encodeURIComponent(version)}/detail`).then(
      (detail) => new Map<string, number>(detail.chunks.map((c: { id: string; index: number }) => [c.id, c.index])),
    );
    found.catch(() => chunkIndexes.delete(key)); // try again next time
    chunkIndexes.set(key, found);
  }
  return found;
}

/** Link to the file at a passage. When the position cannot be read, the link opens the file at its start. */
async function passageHref(docId: string, version: string, chunkId: string): Promise<{ href: string; exact: boolean }> {
  let doan: number | undefined;
  try {
    doan = (await indexesOf(docId, version)).get(chunkId);
  } catch {
    doan = undefined; // said so next to the link
  }
  return { href: links.preview(docId, { v: version, doan }), exact: doan !== undefined };
}

/** About 180 characters around the first mention of `name`, escaped, with the mention marked. */
function snippet(text: string, source: string, name: string): string {
  const flat = prose(text, source).replace(/\s+/g, ' ').trim();
  const at = flat.toLowerCase().indexOf(name.toLowerCase());
  const start = Math.max(0, at - 70);
  const end = Math.min(flat.length, start + 180);
  const head = start ? '…' : '';
  const tail = end < flat.length ? '…' : '';
  if (at < 0) return esc(flat.slice(0, end)) + tail;
  const after = at + name.length;
  return `${head}${esc(flat.slice(start, at))}<mark class="ml-hit">${esc(flat.slice(at, after))}</mark>${esc(flat.slice(after, end))}${tail}`;
}

// ---------- Topic map ----------
let topicSource = 'all';
let selectedTopicId: string | null = null;
let topicSeq = 0;

async function loadTopicMap() {
  const stage = $('topic-treemap-container');
  const panel = $('topic-detail-panel');
  const seq = ++topicSeq;
  if (!stage.querySelector('.tm-tile')) stage.innerHTML = skeleton(5);
  try {
    const data = await apiFetch<TopicMapPayload>(`/topics?source=${encodeURIComponent(topicSource)}`);
    if (seq !== topicSeq) return;
    $('topic-summary-meta').textContent = `${data.topic_count} chủ đề · ${data.total_items} đoạn nội dung`;
    const selected = data.topics.find((t) => t.id === selectedTopicId) ?? data.topics[0];
    panel.hidden = !selected;
    if (!selected) {
      stage.innerHTML = emptyState({
        title: 'Chưa có đủ dữ liệu để lập bản đồ chủ đề',
        description: 'Tải lên ít nhất một tệp hoặc lưu vài ký ức để hệ thống phân nhóm chủ đề.',
        iconName: 'grid',
        action: { label: 'Mở Tệp', href: links.drive() },
      });
      return rendered();
    }
    const select = (topic: TopicCluster) => {
      selectedTopicId = topic.id;
      renderTopicDetail(topic);
    };
    selectedTopicId = selected.id;
    renderTopicTreemap(stage, data, selected.id, select);
    renderTopicDetail(selected);
    rendered();
  } catch (err) {
    if (seq !== topicSeq) return;
    $('topic-summary-meta').textContent = '';
    panel.hidden = true;
    stage.innerHTML = errorState('Không tải được bản đồ chủ đề', err, { retry: true });
    onRetry(stage, loadTopicMap);
  }
}

async function renderTopicDetail(topic: TopicCluster) {
  const panel = $('topic-detail-panel');
  const chips = topic.top_entities
    .slice(0, 5)
    .map((e) => `<button type="button" class="ml-ex-chip" data-entity="${esc(e.id)}">${esc(e.name)} · ${e.mentions}</button>`)
    .join('');
  panel.dataset.topic = topic.id;
  panel.innerHTML = `
    <div class="ml-ex-block">
      <span class="ds-text-callout ds-fg-secondary">${topic.item_count} đoạn (${topic.share_pct}%) · ${esc(topic.primary_source)}</span>
      <h2 class="ds-text-title-2 ml-ex-title">${esc(topic.label)}</h2>
    </div>
    <div class="ml-ex-block">
      <h3 class="ml-section-label">5 thực thể chính</h3>
      <div class="ml-ex-pills">${chips || '<span class="ds-text-callout ds-fg-secondary">Không có thực thể nổi bật</span>'}</div>
    </div>
    <div class="ml-ex-block">
      <h3 class="ml-section-label">Đoạn tiêu biểu trong chủ đề</h3>
      ${topic.representative_chunks
        .map(
          (c, i) => `<div class="ml-ex-card">
            <span class="ds-text-body">${esc(prose(c.preview, c.source_label))}</span>
            <span class="ds-text-callout ds-fg-secondary" data-source="${i}">${esc(c.source_label)}${c.heading ? ` · ${esc(c.heading)}` : ''}</span>
          </div>`,
        )
        .join('')}
    </div>`;

  // Document passages become links once their position is known.
  for (const [i, c] of topic.representative_chunks.entries()) {
    if (!c.document_id || !c.version) continue;
    const { href } = await passageHref(c.document_id, c.version, c.id);
    const line = panel.dataset.topic === topic.id && panel.querySelector(`[data-source="${i}"]`);
    if (line) line.innerHTML = `<a href="${esc(href)}">${line.innerHTML}</a>`;
  }
}

// ---------- Ego graph ----------
let renderer: EgoGraphRenderer;
let egoEntity = '';
let egoDepth = 1;
let egoType = '';
let egoData: EgoGraphPayload | null = null;
let egoSeq = 0;
let passageSeq = 0;

const openEntity = (id: string) => navigate(links.explore('do-thi', id));

function showGraphChrome(visible: boolean) {
  for (const el of document.querySelectorAll<HTMLElement>('[data-ego-chrome]')) el.hidden = !visible;
  $('ego-alt').hidden = !visible;
}

/** Message in place of the graph, and nothing about an entity around it. */
function graphMessage(html: string) {
  egoData = null;
  passageSeq++;
  renderer.clear();
  showGraphChrome(false);
  $('ego-inspector').hidden = true;
  $('ego-stage').innerHTML = html;
}

async function loadSuggestions() {
  const box = $('ego-suggestions');
  try {
    const table = await apiFetch('/knowledge/table?view=entities&min_mentions=1&hide_single_syllable=true&limit=60');
    const rows: { id: string; name: string }[] = table.rows;
    $('ego-entity-datalist').innerHTML = rows.map((e) => `<option value="${esc(e.name)}"></option>`).join('');
    box.innerHTML = rows.length
      ? `<span class="ds-text-callout ds-fg-secondary">Gợi ý:</span>` +
        rows.slice(0, 8).map((e) => `<button type="button" class="ml-ex-chip" data-entity="${esc(e.id)}">${esc(e.name)}</button>`).join('')
      : '';
  } catch (err) {
    const status = err instanceof ApiError ? err.status : 0;
    const why = status === 401 ? 'cần đăng nhập' : status === 403 ? 'không có quyền truy cập' : (err as Error).message;
    box.innerHTML = `<span class="ds-text-callout ds-fg-red" role="alert">Không tải được gợi ý: ${esc(why)}</span>`;
  }
}

async function loadEgoGraph(entityId: string) {
  egoEntity = entityId;
  const seq = ++egoSeq;
  $('ego-suggestions').hidden = true;
  if (!egoData) graphMessage(skeleton(5));

  const params = new URLSearchParams({
    depth: String(egoDepth),
    limit: '15',
    include_cooccurrence: String(isOn('ego-show-cooccur')),
    min_cooccurrence: '3',
  });
  if (egoType) params.set('entity_type', egoType);

  try {
    const data = await apiFetch<EgoGraphPayload>(`/entities/${encodeURIComponent(entityId)}/neighbors?${params}`);
    if (seq !== egoSeq) return;
    egoData = data;
    $input('ego-entity-input').value = data.center.name;
    showGraphChrome(true);
    $('ego-inspector').hidden = false;
    renderer.render(data);
    renderGraphTable(data);
    renderInspector(data);
  } catch (err) {
    if (seq !== egoSeq) return;
    $('ego-suggestions').hidden = false;
    if (err instanceof ApiError && err.status === 404) {
      graphMessage(emptyState({ title: `Không tìm thấy thực thể “${entityId}”`, description: 'Chọn một gợi ý ở trên hoặc một dòng trong Bảng.', iconName: 'searchOff' }));
    } else {
      graphMessage(errorState('Không tải được đồ thị', err, { retry: true }));
      onRetry($('ego-stage'), () => loadEgoGraph(entityId));
    }
    rendered();
  }
}

/** The same graph as rows, for screen readers and small screens. */
function renderGraphTable(data: EgoGraphPayload) {
  const names = new Map(data.nodes.map((n) => [n.id, n.name]));
  const rows = data.nodes
    .filter((n) => n.id !== data.center.id)
    .map((node) => {
      const relations = data.edges
        .filter((e) => e.source === node.id || e.target === node.id)
        .map((e) => `${esc(names.get(e.source))} <span class="ds-fg-key">${esc(e.predicate_label)}</span> ${esc(names.get(e.target))}`);
      return `<tr>
        <th scope="row"><a href="${esc(links.explore('do-thi', node.id))}">${esc(node.name)}</a></th>
        <td>${typeBadge(node.type)}</td>
        <td class="is-num">${node.mentions}</td>
        <td>${relations.join('<br />')}</td>
      </tr>`;
    });
  $('ego-alt-body').innerHTML = rows.length
    ? `<table class="ml-ex-table"><thead><tr><th scope="col">Thực thể</th><th scope="col">Loại</th><th scope="col" class="is-num">Lần nhắc</th><th scope="col">Liên kết</th></tr></thead><tbody>${rows.join('')}</tbody></table>`
    : '<p class="ds-text-body ds-fg-secondary">Chưa có thực thể liên quan.</p>';
}

function metaLine(data: EgoGraphPayload, stated: EgoEdge[]): string {
  const center = data.center.id;
  const shared = data.edges.filter((e) => isCooccurrence(e) && (e.source === center || e.target === center)).length;
  const parts = [`${data.center.mentions} lần nhắc`, `${stated.length} quan hệ`];
  if (shared) parts.push(`${shared} liên kết cùng ngữ cảnh`);
  if (data.hidden_cooccurrence_count) {
    const why = isOn('ego-show-cooccur') ? 'dưới 3 lần' : 'đang ẩn';
    parts.push(`${data.hidden_cooccurrence_count} liên kết cùng ngữ cảnh ${why}`);
  }
  return parts.join(' · ');
}

function renderInspector(data: EgoGraphPayload) {
  const node = data.center;
  const panel = $('ego-inspector');
  const names = new Map(data.nodes.map((n) => [n.id, n.name]));
  const stated = data.edges.filter((e) => !isCooccurrence(e) && (e.source === node.id || e.target === node.id));
  const name = (id: string) =>
    id === node.id ? esc(node.name) : `<a href="${esc(links.explore('do-thi', id))}">${esc(names.get(id) ?? id)}</a>`;

  panel.innerHTML = `
    <div class="ml-ex-block">
      ${typeBadge(node.type)}
      <h2 class="ds-text-title-1-em ml-ex-title" title="${esc(node.name)}">${esc(node.name)}</h2>
      <span class="ds-text-callout ds-fg-secondary">${metaLine(data, stated)}</span>
    </div>
    ${
      node.evidence_sentence
        ? `<blockquote class="ml-ex-quote"><p class="ds-text-body">“${esc(prose(node.evidence_sentence))}”</p>
             <footer class="ds-text-callout ds-fg-secondary" data-quote-source>${esc(node.evidence_refs.join(' · '))}</footer></blockquote>`
        : ''
    }
    <div class="ml-ex-block">
      <h3 class="ml-section-label">Quan hệ · ${stated.length}</h3>
      ${
        stated
          .map(
            (e, i) => `<div class="ml-ex-card">
              <span class="ds-text-body-em">${name(e.source)} <span class="ds-fg-key">${esc(e.predicate_label)}</span> ${name(e.target)}${e.weight > 1 ? ` ×${e.weight}` : ''}</span>
              <span class="ds-text-callout ds-fg-secondary">${e.evidence_sentence ? `“${esc(prose(e.evidence_sentence))}” · ` : ''}<span data-relation="${i}">${esc(e.source_label)}</span></span>
            </div>`,
          )
          .join('') || '<span class="ds-text-callout ds-fg-secondary">Chưa có quan hệ được nêu rõ.</span>'
      }
    </div>
    <div class="ml-ex-block">
      <h3 class="ml-section-label" id="ego-passages-title">Đoạn nguồn</h3>
      <div class="ml-ex-block" id="ego-passages"></div>
    </div>
    <a class="ds-btn ds-btn--secondary ml-ex-start" href="${esc(links.ask({ q: node.name }))}">Tìm mọi đoạn nhắc tới</a>`;

  loadPassages(data, stated);
}

async function loadPassages(data: EgoGraphPayload, stated: EgoEdge[]) {
  const seq = ++passageSeq;
  const node = data.center;
  const list = $('ego-passages');
  list.innerHTML = skeleton(2);
  let rows: Passage[];
  try {
    const found = await apiFetch(`/knowledge/table?view=chunks&limit=500&q=${encodeURIComponent(node.name)}`);
    rows = found.rows;
  } catch (err) {
    if (seq !== passageSeq) return;
    list.innerHTML = errorState('Không tải được đoạn nguồn', err, { retry: true });
    onRetry(list, () => loadPassages(data, stated));
    return rendered();
  }
  if (seq !== passageSeq) return;

  // The search also matches file names: keep the passages that really mention the entity, tagged ones first.
  const needle = node.name.toLowerCase();
  const tagged = rows.filter((r) => r.entities.some((e) => e.toLowerCase() === needle));
  const mentions = tagged.length ? tagged : rows.filter((r) => r.text.toLowerCase().includes(needle));

  const draw = async (count: number) => {
    const shown = mentions.slice(0, count);
    const hrefs = await Promise.all(shown.map((r) => passageHref(r.document_id, r.version, r.id)));
    if (seq !== passageSeq) return;
    $('ego-passages-title').textContent = `Đoạn nguồn · ${mentions.length}`;
    list.innerHTML = shown.length
      ? shown
          .map(
            (r, i) => `<a class="ml-ex-card" href="${esc(hrefs[i].href)}">
              <span class="ds-text-callout-em ml-ex-file" title="${esc(r.filename)}">${esc(r.filename)}</span>
              <span class="ds-text-callout ds-fg-secondary">${snippet(r.text, r.filename, node.name)}</span>
              ${hrefs[i].exact ? '' : '<span class="ds-text-callout ds-fg-secondary">Không xác định được vị trí đoạn: mở đầu tệp.</span>'}
            </a>`,
          )
          .join('')
      : '<span class="ds-text-callout ds-fg-secondary">Không có đoạn tài liệu nào nhắc tới. Thực thể này đến từ ký ức.</span>';
    if (mentions.length > count) {
      list.insertAdjacentHTML('beforeend', `<button type="button" class="ds-btn ds-btn--ghost ds-btn--sm ml-ex-start">Xem thêm ${mentions.length - count} đoạn</button>`);
      list.querySelector('button')!.addEventListener('click', () => draw(count + 10));
    }
  };
  await draw(4);
  if (seq !== passageSeq) return;
  rendered();

  // Name the file of the quoted sentence, and link each relation to its passage.
  const link = async (row: Passage) => `<a href="${esc((await passageHref(row.document_id, row.version, row.id)).href)}">${esc(row.filename)}</a>`;
  const flat = (text: string) => text.replace(/\s+/g, ' ');
  const quoted = node.evidence_sentence && rows.find((r) => flat(r.text).includes(flat(node.evidence_sentence)));
  if (quoted) {
    const html = await link(quoted);
    const footer = seq === passageSeq && $('ego-inspector').querySelector('[data-quote-source]');
    if (footer) footer.innerHTML = html;
  }
  for (const [i, edge] of stated.entries()) {
    const row = rows.find((r) => r.id === edge.evidence_id);
    if (!row) continue;
    const html = await link(row);
    const slot = seq === passageSeq && $('ego-inspector').querySelector(`[data-relation="${i}"]`);
    if (slot) slot.innerHTML = html;
  }
}

// ---------- Entity table ----------
type EntityRow = {
  id: string;
  name: string;
  type: string;
  mentions: number;
  degree: number;
  evidence_sentence: string;
  evidence_refs: string[];
};
type Sort = 'mentions' | 'name' | 'degree';

const PAGE = 25;
const FETCH_LIMIT = 500; // the most one call returns
const SORTS: Record<Sort, { label: string; compare: (a: EntityRow, b: EntityRow) => number }> = {
  mentions: { label: 'Nhắc nhiều nhất', compare: (a, b) => b.mentions - a.mentions },
  name: { label: 'Tên A → Z', compare: (a, b) => a.name.localeCompare(b.name, 'vi') },
  degree: { label: 'Nhiều liên kết nhất', compare: (a, b) => b.degree - a.degree },
};

let tableRows: EntityRow[] = [];
let tableTotal = 0;
let tableType = '';
let tableSort: Sort = 'mentions';
let tablePage = 0;
let tableSeq = 0;
let searchTimer: number | undefined;

async function loadEntityTable() {
  const q = $input('ent-table-q').value.trim();
  const clean = isOn('ent-table-clean');
  const params = new URLSearchParams({
    view: 'entities',
    limit: String(FETCH_LIMIT),
    min_mentions: clean ? '2' : '1',
    hide_single_syllable: String(clean),
  });
  if (q) params.set('q', q);
  if (tableType) params.set('entity_type', tableType);

  const seq = ++tableSeq;
  const state = $('ent-table-state');
  if (!tableRows.length) state.innerHTML = skeleton(4);
  try {
    const data = await apiFetch(`/knowledge/table?${params}`);
    if (seq !== tableSeq) return;
    tableRows = data.rows;
    tableTotal = data.total;
    state.innerHTML = tableRows.length
      ? ''
      : emptyState({
          title: 'Không có thực thể nào phù hợp',
          description: clean ? 'Thử tắt bộ lọc ẩn thực thể ít xuất hiện.' : 'Đổi từ khoá hoặc loại, hoặc đưa thêm tệp vào chỉ mục.',
          iconName: 'searchOff',
        });
    renderTable();
    rendered();
  } catch (err) {
    if (seq !== tableSeq) return;
    tableRows = [];
    tableTotal = 0;
    renderTable();
    state.innerHTML = errorState('Không tải được bảng thực thể', err, { retry: true });
    onRetry(state, loadEntityTable);
    rendered();
  }
}

function renderTable() {
  const rows = [...tableRows].sort(SORTS[tableSort].compare);
  const pages = Math.max(1, Math.ceil(rows.length / PAGE));
  tablePage = Math.min(tablePage, pages - 1);

  $('ent-table-sort').querySelector('[data-label]')!.textContent = `Sắp xếp: ${SORTS[tableSort].label}`;
  for (const th of document.querySelectorAll<HTMLElement>('[data-sort-col]')) {
    const active = th.dataset.sortCol === tableSort;
    if (active) th.setAttribute('aria-sort', tableSort === 'name' ? 'ascending' : 'descending');
    else th.removeAttribute('aria-sort');
  }
  $('ent-table-count').textContent =
    tableTotal > rows.length
      ? `${formatNumber(tableTotal)} thực thể, hiện ${rows.length} được nhắc nhiều nhất`
      : `${formatNumber(tableTotal)} thực thể`;

  $('ent-table-body').innerHTML = rows
    .slice(tablePage * PAGE, (tablePage + 1) * PAGE)
    .map((r) => {
      const source = esc(r.evidence_refs.slice(0, 2).join(' · '));
      return `<tr>
        <th scope="row">
          <a href="${esc(links.explore('do-thi', r.id))}" title="${esc(r.name)}">${esc(r.name)}</a>
          ${tableSort === 'degree' ? `<span class="ds-text-callout ds-fg-secondary">${r.degree} liên kết</span>` : ''}
        </th>
        <td>${typeBadge(r.type)}</td>
        <td class="is-num" data-label="Lần nhắc">${r.mentions}</td>
        <td>${r.evidence_sentence ? `<span class="ds-text-body">“${esc(prose(r.evidence_sentence))}”</span> ` : ''}<span class="ds-text-callout ds-fg-secondary">${source || '—'}</span></td>
      </tr>`;
    })
    .join('');

  const pager = $('ent-table-pages');
  pager.hidden = pages < 2;
  $('ent-table-page').textContent = `Trang ${tablePage + 1}/${pages}`;
  pager.querySelector<HTMLButtonElement>('[data-page="-1"]')!.disabled = tablePage === 0;
  pager.querySelector<HTMLButtonElement>('[data-page="1"]')!.disabled = tablePage >= pages - 1;
}

function sortTable(sort: Sort) {
  tableSort = sort;
  tablePage = 0;
  renderTable();
}

/** Another server, tenant or key: nothing read with the old one may stay on the page. */
function forget() {
  topicSeq++;
  egoSeq++;
  passageSeq++;
  tableSeq++;
  chunkIndexes.clear();
  selectedTopicId = null;
  $('topic-treemap-container').replaceChildren();
  $('topic-detail-panel').replaceChildren();
  $('topic-summary-meta').textContent = '';
  egoEntity = '';
  $input('ego-entity-input').value = '';
  for (const id of ['ego-suggestions', 'ego-entity-datalist', 'ego-inspector', 'ego-alt-body']) $(id).replaceChildren();
  graphMessage('');
  tableRows = [];
  tableTotal = 0;
  tablePage = 0;
  $input('ent-table-q').value = '';
  $('ent-table-state').replaceChildren();
  renderTable();
  // Another tab can change the identity while this screen is open: read again.
  if (shownView && lastRoute) {
    shownView = null;
    show(lastRoute);
  }
}

// ---------- Screen ----------
const tabs = () => Array.from(document.querySelectorAll<HTMLButtonElement>('[data-explore-view]'));
const viewOf = (tab: HTMLElement) => (Object.keys(PANELS) as ExploreView[]).find((v) => PANELS[v] === tab.dataset.exploreView)!;
const openView = (view: ExploreView) => navigate(links.explore(view, view === 'do-thi' ? egoEntity : undefined));

export function init() {
  onIdentityChange(forget);
  mountPipelineBar($('explore-pipeline'), 'triThuc');

  for (const [index, tab] of tabs().entries()) {
    tab.addEventListener('click', () => openView(viewOf(tab)));
    tab.addEventListener('keydown', (ev) => {
      const step = ev.key === 'ArrowRight' ? 1 : ev.key === 'ArrowLeft' ? -1 : 0;
      if (!step) return;
      ev.preventDefault();
      const next = tabs()[(index + step + tabs().length) % tabs().length];
      next.focus();
      openView(viewOf(next));
    });
  }
  // Entity chips of the topic panel and of the suggestions.
  delegate($('screen-explore'), 'click', 'button[data-entity]', (chip) => openEntity(chip.dataset.entity!));

  const sources = Array.from(document.querySelectorAll<HTMLButtonElement>('[data-topic-source]'));
  for (const button of sources) {
    button.addEventListener('click', () => {
      topicSource = button.dataset.topicSource!;
      for (const other of sources) other.setAttribute('aria-pressed', String(other === button));
      selectedTopicId = null;
      loadTopicMap();
    });
  }

  renderer = new EgoGraphRenderer($('ego-stage'), $('ego-tooltip'), openEntity, () => {
    $('ego-inspector').scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  });
  $('ego-search-form').addEventListener('submit', (ev) => {
    ev.preventDefault();
    const value = $input('ego-entity-input').value.trim();
    if (value) openEntity(value);
  });
  const reload = () => egoEntity && loadEgoGraph(egoEntity);
  bindSwitch('btn-ego-depth', (on) => {
    egoDepth = on ? 2 : 1;
    reload();
  });
  bindSwitch('ego-show-cooccur', reload);
  typeMenu('ego-type-filter', (type) => {
    egoType = type;
    reload();
  });
  $('btn-ego-zoom-in').addEventListener('click', () => renderer.zoomBy(1.18));
  $('btn-ego-zoom-out').addEventListener('click', () => renderer.zoomBy(0.84));
  $('btn-ego-reset').addEventListener('click', () => renderer.resetView());

  $('ent-table-q').addEventListener('input', () => {
    window.clearTimeout(searchTimer);
    tablePage = 0;
    searchTimer = window.setTimeout(loadEntityTable, 180);
  });
  typeMenu('ent-table-type', (type) => {
    tableType = type;
    tablePage = 0;
    loadEntityTable();
  });
  bindSwitch('ent-table-clean', () => {
    tablePage = 0;
    loadEntityTable();
  });
  const sortButton = $('ent-table-sort');
  sortButton.innerHTML = `<span data-label></span>${icon('chevronDown', { size: 10 })}`;
  sortButton.addEventListener('click', () =>
    openMenu(
      sortButton,
      (Object.keys(SORTS) as Sort[]).map((sort) => ({ label: SORTS[sort].label, onSelect: () => sortTable(sort) })),
    ),
  );
  for (const button of document.querySelectorAll<HTMLButtonElement>('[data-sort]')) {
    button.addEventListener('click', () => sortTable(button.dataset.sort as Sort));
  }
  for (const button of document.querySelectorAll<HTMLButtonElement>('#ent-table-pages [data-page]')) {
    button.addEventListener('click', () => {
      tablePage += Number(button.dataset.page);
      renderTable();
    });
  }
}

export function show(route: Route) {
  // "#/tri-thuc" alone goes back to the view used last.
  if (!route.view) return navigate(links.explore(activeView), { replace: true });
  const view = route.view;
  lastRoute = route;
  // The address must name what is on screen.
  if (view === 'do-thi' && !route.query.get('thuc-the') && egoEntity) {
    return navigate(links.explore(view, egoEntity), { replace: true });
  }
  const entering = shownView !== view;
  activeView = shownView = view;
  scrollPending = true;
  if (entering) chunkIndexes.clear(); // documents may have been processed again meanwhile

  $('explore-subtitle').textContent = SUBTITLES[view];
  for (const tab of tabs()) {
    const selected = tab.dataset.exploreView === PANELS[view];
    tab.setAttribute('aria-selected', String(selected));
    tab.tabIndex = selected ? 0 : -1;
  }
  for (const [name, panel] of Object.entries(PANELS)) $(`explore-view-${panel}`).hidden = name !== view;

  if (view === 'chu-de') return void loadTopicMap();
  if (view === 'bang') return void loadEntityTable();
  if (entering) loadSuggestions();
  const entity = route.query.get('thuc-the');
  if (!entity) {
    egoSeq++;
    $('ego-suggestions').hidden = false;
    graphMessage(
      emptyState({ title: 'Chọn một thực thể để xem liên kết', description: 'Gõ tên vào ô tìm kiếm hoặc chọn một gợi ý ở trên.', iconName: 'graph' }),
    );
    return rendered();
  }
  if (entity !== egoEntity) {
    egoDepth = 1;
    $('btn-ego-depth').setAttribute('aria-checked', 'false');
  }
  loadEgoGraph(entity);
}

export function hide() {
  shownView = null;
  scrollPending = false;
  topicSeq++;
  egoSeq++;
  passageSeq++;
  tableSeq++;
  window.clearTimeout(searchTimer);
  $('ego-tooltip').hidden = true;
}
