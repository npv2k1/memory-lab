/** "Tri thức": topic map, ego graph and entity table at #/tri-thuc/{chu-de|do-thi|bang}?thuc-the= */
import { apiFetch } from '../core/api';
import { $, $input, $select, esc } from '../core/dom';
import { links, navigate, type ExploreView, type Route } from '../core/router';
import {
  renderTopicTreemap,
  EgoGraphRenderer,
  ENTITY_TYPE_META,
  entityTypeLabel,
  type TopicMapPayload,
  type TopicCluster,
  type EgoGraphPayload,
  type EgoNode,
} from '../viz';

const SUBTITLES: Record<ExploreView, string> = {
  'chu-de': 'Kho tri thức của bạn đang nói về những chủ đề nào?',
  'do-thi': 'Chọn một thực thể để xem những mối liên kết quan trọng nhất xung quanh nó.',
  bang: 'Danh sách thực thể nổi bật kèm câu trích dẫn chứng cứ trực tiếp từ tài liệu và ký ức.',
};
// Values of data-explore-view and ids of the panels.
const PANELS: Record<ExploreView, string> = { 'chu-de': 'topics', 'do-thi': 'ego', bang: 'table' };

let activeView: ExploreView = 'chu-de';
let shownView: ExploreView | null = null; // null while the screen is hidden

let topicSource: 'all' | 'documents' | 'memory' = 'all';
let topicDataCache: TopicMapPayload | null = null;
let selectedTopicId: string | null = null;

let egoRenderer: EgoGraphRenderer | null = null;
let egoCurrentEntity = '';
let egoDepth = 1;
let egoPayloadCache: EgoGraphPayload | null = null;
let egoSeq = 0;

const openEntity = (id: string) => navigate(links.explore('do-thi', id));

async function loadTopicMap() {
  const stage = $('topic-treemap-container');
  stage.innerHTML = `<div class="empty-state"><div class="empty-title">Đang phân nhóm chủ đề…</div></div>`;
  try {
    const data: TopicMapPayload = await apiFetch(`/topics?source=${encodeURIComponent(topicSource)}`);
    topicDataCache = data;
    $('topic-summary-meta').textContent = `${data.topic_count} chủ đề · ${data.total_items} đoạn nội dung`;
    if (data.topics.length && (!selectedTopicId || !data.topics.some((t) => t.id === selectedTopicId))) {
      selectedTopicId = data.topics[0].id;
    }
    const select = (topic: TopicCluster) => {
      selectedTopicId = topic.id;
      renderTopicTreemap(stage, data, selectedTopicId, select);
      renderTopicDetail(topic);
    };
    renderTopicTreemap(stage, data, selectedTopicId, select);
    const activeTopic = data.topics.find((t) => t.id === selectedTopicId);
    if (activeTopic) renderTopicDetail(activeTopic);
    else {
      $('topic-detail-panel').innerHTML = `<div class="empty-state" style="padding:28px 12px;"><div class="empty-title">Chưa có chủ đề</div><p class="empty-sub">Hãy thêm tài liệu hoặc ký ức để xem bản đồ chủ đề.</p></div>`;
    }
  } catch (err: any) {
    stage.innerHTML = `<div class="empty-state"><div class="empty-title">Không thể tải bản đồ chủ đề</div><p class="empty-sub">${esc(err.message)}</p></div>`;
  }
}

function renderTopicDetail(topic: TopicCluster) {
  const panel = $('topic-detail-panel');
  const totalItems = Math.max(1, topicDataCache?.total_items || topic.item_count);
  const pct = topic.share_pct ?? Math.round((topic.item_count * 1000) / totalItems) / 10;
  const entsHtml = topic.top_entities.length
    ? topic.top_entities
        .slice(0, 5)
        .map((e: any) => `<button type="button" class="entity-chip" data-jump-entity="${esc(e.id)}">${esc(e.name)} <span style="opacity:.65">(${e.mentions ?? e.count ?? 1})</span></button>`)
        .join('')
    : `<span style="font-size:12.5px;color:var(--ink-muted);">Không có thực thể nổi bật</span>`;

  const chunksHtml = topic.representative_chunks
    .map(
      (c) => `
      <div class="topic-chunk-card">
        <div class="topic-chunk-src">${c.source_type === 'document' ? '📄' : '🧠'} ${esc(c.source_label)}${c.heading ? ' · ' + esc(c.heading) : ''}</div>
        <div class="topic-chunk-text">${esc(c.preview)}</div>
      </div>
    `,
    )
    .join('');

  panel.innerHTML = `
    <div>
      <div style="font-size:12px;font-weight:600;color:var(--accent);">${topic.item_count} đoạn (${pct}%) · ${esc(topic.primary_source)}</div>
      <h3 style="margin:4px 0 0;font-size:17px;">${esc(topic.label)}</h3>
    </div>
    <div>
      <div class="aside-title">5 thực thể chính</div>
      <div style="display:flex;flex-wrap:wrap;gap:6px;">${entsHtml}</div>
    </div>
    <div style="display:flex;flex-direction:column;gap:8px;">
      <div class="aside-title">Đoạn tiêu biểu trong chủ đề</div>
      ${chunksHtml}
    </div>
  `;

  panel.querySelectorAll<HTMLButtonElement>('[data-jump-entity]').forEach((btn) => {
    btn.addEventListener('click', () => openEntity(btn.dataset.jumpEntity!));
  });
}

function renderer(): EgoGraphRenderer {
  egoRenderer ??= new EgoGraphRenderer(
    $('ego-stage'),
    $('ego-tooltip'),
    openEntity,
    (node) => renderEgoInspector(egoPayloadCache, node),
  );
  return egoRenderer;
}

async function loadSuggestions() {
  const sugWrap = $('ego-suggestions');
  try {
    const tbl = await apiFetch('/knowledge/table?view=entities&min_mentions=1&hide_single_syllable=true&limit=60');
    const top: any[] = tbl.rows || [];
    $('ego-entity-datalist').innerHTML = top.map((e) => `<option value="${esc(e.name)}"></option>`).join('');
    sugWrap.innerHTML = top.length
      ? `<span style="font-size:12.5px;color:var(--ink-muted);">Gợi ý:</span>` +
        top
          .slice(0, 8)
          .map((e) => `<button type="button" class="entity-chip" data-pick-ego="${esc(e.id)}">${esc(e.name)}</button>`)
          .join('')
      : '';
    sugWrap.querySelectorAll<HTMLButtonElement>('[data-pick-ego]').forEach((btn) => {
      btn.addEventListener('click', () => openEntity(btn.dataset.pickEgo!));
    });
  } catch (err: any) {
    sugWrap.innerHTML = `<span style="font-size:12.5px;color:var(--danger);">Không tải được gợi ý: ${esc(err.message)}</span>`;
  }
}

async function loadEgoGraph(entityId: string, depth: number) {
  const cleanId = entityId.trim();
  if (!cleanId) return;
  egoCurrentEntity = cleanId;
  egoDepth = depth;
  const seq = ++egoSeq;

  const btnDepth = $('btn-ego-depth');
  btnDepth.dataset.depth = String(depth);
  btnDepth.textContent = depth >= 2 ? 'Thu gọn bước 1' : 'Mở rộng bước 2';
  btnDepth.classList.toggle('btn-primary', depth >= 2);

  const params = new URLSearchParams({
    depth: String(depth),
    limit: '15',
    include_cooccurrence: String($input('ego-show-cooccur').checked),
    min_cooccurrence: '3',
  });
  const entityType = $select('ego-type-filter').value;
  if (entityType) params.set('entity_type', entityType);

  try {
    const data: EgoGraphPayload = await apiFetch(`/entities/${encodeURIComponent(cleanId)}/neighbors?${params.toString()}`);
    if (seq !== egoSeq) return;
    egoPayloadCache = data;
    $input('ego-entity-input').value = data.center.name;

    $('ego-cooccur-label').textContent =
      data.hidden_cooccurrence_count > 0
        ? `Hiện thêm ${data.hidden_cooccurrence_count} liên kết cùng ngữ cảnh (≥ 3 lần)`
        : 'Hiện liên kết cùng ngữ cảnh (≥ 3 lần)';

    renderer().render(data);
    renderEgoInspector(data, data.center);
  } catch {
    if (seq !== egoSeq) return;
    egoRenderer = null; // its SVG is replaced below
    $('ego-stage').innerHTML = `
      <div class="empty-state" style="padding-top:150px;">
        <div class="empty-title">Không tìm thấy thực thể “${esc(cleanId)}”</div>
        <p class="empty-sub">Hãy chọn một thực thể từ danh sách gợi ý hoặc từ Bảng thực thể.</p>
      </div>
    `;
  }
}

function renderEgoInspector(data: EgoGraphPayload | null, node: EgoNode) {
  const box = $('ego-inspector');
  if (!data) return;
  const meta = ENTITY_TYPE_META[node.type] || ENTITY_TYPE_META.concept;
  const nodeMap = new Map(data.nodes.map((n) => [n.id, n]));
  const rels = data.edges.filter((e) => e.source === node.id || e.target === node.id);

  const relsHtml = rels.length
    ? rels
        .map((e) => {
          const isOut = e.source === node.id;
          const other = nodeMap.get(isOut ? e.target : e.source);
          return `
            <div class="topic-chunk-card">
              <div style="font-size:13px;">
                <strong>${esc(isOut ? node.name : other?.name || e.source)}</strong>
                <span style="color:var(--accent);font-weight:600;"> ${esc(e.predicate_label)} </span>
                <strong>${esc(isOut ? other?.name || e.target : node.name)}</strong>
                ${e.weight > 1 ? `<span class="tag-pill" style="margin-left:4px;">×${e.weight}</span>` : ''}
              </div>
              ${e.evidence_sentence ? `<div style="font-size:12px;color:var(--ink-secondary);margin-top:4px;">“${esc(e.evidence_sentence)}”</div>` : ''}
            </div>
          `;
        })
        .join('')
    : `<div style="font-size:13px;color:var(--ink-muted);">Chưa có quan hệ rõ ràng trực tiếp. Bạn có thể bật “Hiện liên kết cùng ngữ cảnh” ở phía trên.</div>`;

  box.innerHTML = `
    <div>
      <span class="type-badge" style="background:${meta.bg};color:${meta.color};">${esc(entityTypeLabel(node.type))}</span>
      <h3 style="margin:6px 0 2px;font-size:17px;">${esc(node.name)}</h3>
      <div style="font-size:12.5px;color:var(--ink-muted);">${node.mentions} lần nhắc · ${data.stats.node_count - 1} thực thể liên kết</div>
    </div>
    ${node.evidence_sentence ? `<div class="topic-chunk-card"><div class="topic-chunk-src">Trích dẫn tiêu biểu</div><div class="topic-chunk-text">“${esc(node.evidence_sentence)}”</div></div>` : ''}
    <div style="display:flex;flex-direction:column;gap:8px;">
      <div class="aside-title">Quan hệ (${rels.length})</div>
      ${relsHtml}
    </div>
  `;
}

async function loadEntityTable() {
  const q = $input('ent-table-q').value.trim();
  const type = $select('ent-table-type').value;
  const clean = $input('ent-table-clean').checked;

  const params = new URLSearchParams({
    view: 'entities',
    limit: '150',
    min_mentions: clean ? '2' : '1',
    hide_single_syllable: String(clean),
  });
  if (q) params.set('q', q);
  if (type) params.set('entity_type', type);

  const tbody = $('ent-table-body');
  try {
    const data = await apiFetch(`/knowledge/table?${params.toString()}`);
    $('ent-table-count').textContent = `${data.total} thực thể`;

    if (!data.rows.length) {
      tbody.innerHTML = `<tr><td colspan="5" style="text-align:center;padding:36px;color:var(--ink-muted);">Không có thực thể nào phù hợp. Thử bỏ chọn bộ lọc ẩn thực thể ít xuất hiện.</td></tr>`;
      return;
    }

    tbody.innerHTML = data.rows
      .map((r: any) => {
        const meta = ENTITY_TYPE_META[r.type] || ENTITY_TYPE_META.concept;
        const quote = r.evidence_sentence
          ? `“${esc(r.evidence_sentence)}”`
          : `<span style="color:var(--ink-muted);">${esc((r.evidence_refs || []).join(', ') || '—')}</span>`;
        const srcHint = (r.evidence_refs || []).length
          ? `<div style="font-size:11.5px;color:var(--ink-muted);margin-top:3px;">${esc(r.evidence_refs.slice(0, 2).join(' · '))}</div>`
          : '';
        return `
          <tr>
            <td>
              <a class="btn btn-ghost btn-sm" style="padding:2px 0;font-weight:600;color:var(--accent);" data-table-ego="${esc(r.id)}" href="${esc(links.explore('do-thi', r.id))}">${esc(r.name)}</a>
            </td>
            <td><span class="type-badge" style="background:${meta.bg};color:${meta.color};">${esc(meta.label)}</span></td>
            <td><strong>${r.mentions}</strong></td>
            <td>${r.explicit_degree ?? r.degree}</td>
            <td class="evidence-quote">${quote}${srcHint}</td>
          </tr>
        `;
      })
      .join('');
  } catch (err: any) {
    tbody.innerHTML = `<tr><td colspan="5" style="text-align:center;color:var(--danger);padding:24px;">${esc(err.message)}</td></tr>`;
  }
}

export function init() {
  document.querySelectorAll<HTMLButtonElement>('[data-explore-view]').forEach((btn) => {
    const view = (Object.keys(PANELS) as ExploreView[]).find((v) => PANELS[v] === btn.dataset.exploreView)!;
    btn.addEventListener('click', () => navigate(links.explore(view, view === 'do-thi' ? egoCurrentEntity : undefined)));
  });

  document.querySelectorAll<HTMLButtonElement>('[data-topic-source]').forEach((btn) => {
    btn.addEventListener('click', () => {
      topicSource = btn.dataset.topicSource as typeof topicSource;
      document.querySelectorAll('[data-topic-source]').forEach((b) => b.classList.toggle('is-active', b === btn));
      selectedTopicId = null;
      loadTopicMap();
    });
  });

  $('ego-search-form').addEventListener('submit', (ev) => {
    ev.preventDefault();
    const val = $input('ego-entity-input').value.trim();
    if (val) openEntity(val);
  });
  $('btn-ego-depth').addEventListener('click', () => {
    if (egoCurrentEntity) loadEgoGraph(egoCurrentEntity, egoDepth >= 2 ? 1 : 2);
  });
  for (const id of ['ego-type-filter', 'ego-show-cooccur']) {
    $(id).addEventListener('change', () => {
      if (egoCurrentEntity) loadEgoGraph(egoCurrentEntity, egoDepth);
    });
  }
  $('btn-ego-zoom-in').addEventListener('click', () => egoRenderer?.zoomBy(1.18));
  $('btn-ego-zoom-out').addEventListener('click', () => egoRenderer?.zoomBy(0.84));
  $('btn-ego-reset').addEventListener('click', () => egoRenderer?.resetView());

  let searchTimer: number | undefined;
  $('ent-table-q').addEventListener('input', () => {
    window.clearTimeout(searchTimer);
    searchTimer = window.setTimeout(loadEntityTable, 180);
  });
  $('ent-table-type').addEventListener('change', loadEntityTable);
  $('ent-table-clean').addEventListener('change', loadEntityTable);
}

export function show(route: Route) {
  // "#/tri-thuc" alone goes back to the view used last.
  if (!route.view) return navigate(links.explore(activeView), { replace: true });
  const view = route.view;
  // The address must name what is on screen.
  if (view === 'do-thi' && !route.query.get('thuc-the') && egoCurrentEntity) {
    return navigate(links.explore(view, egoCurrentEntity), { replace: true });
  }
  const entering = shownView !== view;
  activeView = shownView = view;

  $('explore-subtitle').textContent = SUBTITLES[view];
  document.querySelectorAll<HTMLButtonElement>('[data-explore-view]').forEach((btn) => {
    btn.classList.toggle('is-active', btn.dataset.exploreView === PANELS[view]);
  });
  for (const [name, panel] of Object.entries(PANELS)) $(`explore-view-${panel}`).hidden = name !== view;

  if (view === 'chu-de') loadTopicMap();
  else if (view === 'bang') loadEntityTable();
  else {
    if (entering) loadSuggestions();
    const entity = route.query.get('thuc-the');
    if (entity) loadEgoGraph(entity, entity === egoCurrentEntity ? egoDepth : 1);
  }
}

export function hide() {
  shownView = null;
  egoSeq++;
}
