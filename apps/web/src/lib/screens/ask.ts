import { apiFetch, sourceHref } from '../core/api';
import { $, $input, $select, esc, setSelectValue } from '../core/dom';
import { formatRelativeTime } from '../core/format';
import { links, navigate, type Route } from '../core/router';
import { isDevMode } from '../core/store';
import { citationLinks } from '../ui/citationLinks';

type Scope = 'all' | 'documents' | 'memory';

// `pham-vi` in the address: absent = everything.
const SCOPE_PARAM: Record<Scope, 'tep' | 'ky-uc' | ''> = { all: '', documents: 'tep', memory: 'ky-uc' };

const MIME_LABELS: Record<string, string> = {
  'application/pdf': 'PDF',
  'application/vnd.openxmlformats-officedocument.wordprocessingml.document': 'Word',
  'text/markdown': 'Markdown',
  'text/plain': 'Văn bản',
  'text/html': 'HTML',
};

let docsCache: any[] = [];
let memoriesCache: any[] = [];
let askScope: Scope = 'all';
let askSelectedKey = '';
let showSeq = 0; // a newer show() makes older requests stale

function highlightText(text: string, query: string): string {
  const safe = esc(text);
  const terms = Array.from(
    new Set(
      query
        .trim()
        .split(/\s+/)
        .map((t) => t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'))
        .filter((t) => t.length >= 2),
    ),
  ).sort((a, b) => b.length - a.length);
  if (!terms.length) return safe;
  const re = new RegExp(`(${terms.join('|')})`, 'gi');
  return safe.replace(re, '<mark>$1</mark>');
}

function relevanceBarsHtml(score: number, maxScore: number): string {
  const ratio = maxScore > 0 ? Math.max(0.15, Math.min(1, score / maxScore)) : 0.5;
  const lit = Math.max(1, Math.min(5, Math.round(ratio * 5)));
  const heights = [5, 7, 9, 11, 14];
  return `
    <span class="relevance-bars" title="Mức độ phù hợp: ${lit}/5" aria-label="Mức độ phù hợp ${lit} trên 5">
      ${heights.map((h, i) => `<span class="relevance-bar ${i < lit ? 'is-lit' : ''}" style="height:${h}px"></span>`).join('')}
    </span>
  `;
}

/** One option per distinct value; hidden while there is nothing to choose between. */
function fillFilter(id: string, label: string, values: string[], text: (value: string) => string = (v) => v) {
  const select = $select(id);
  const previous = select.value;
  const distinct = Array.from(new Set(values.filter(Boolean))).sort();
  select.innerHTML =
    `<option value="">${label}: Tất cả</option>` +
    distinct.map((v) => `<option value="${esc(v)}">${esc(text(v))}</option>`).join('');
  if (distinct.includes(previous)) select.value = previous;
  select.hidden = distinct.length < (id === 'ask-tag-filter' ? 1 : 2);
}

async function loadAskIdleData() {
  const [docs, mems] = await Promise.all([
    apiFetch('/documents').catch((err) => err as Error),
    apiFetch('/memory/records?limit=50').catch((err) => err as Error),
  ]);
  const docsError = docs instanceof Error ? docs.message : '';
  const memsError = mems instanceof Error ? mems.message : '';
  docsCache = docsError ? [] : docs || [];
  memoriesCache = memsError ? [] : mems || [];

  const docSel = $select('ask-doc-filter');
  const prevDoc = docSel.value;
  docSel.innerHTML =
    `<option value="">Tài liệu: Tất cả</option>` +
    docsCache.map((d) => `<option value="${esc(d.id)}">${esc(d.filename)}</option>`).join('');
  if (prevDoc) docSel.value = prevDoc;

  fillFilter('ask-type-filter', 'Loại file', docsCache.map((d) => d.mime_type), (m) => MIME_LABELS[m] || m);
  fillFilter('ask-tag-filter', 'Nhãn', docsCache.flatMap((d) => d.tags || []));
  fillFilter('ask-bank-filter', 'Bank', [...docsCache, ...memoriesCache].map((x) => x.bank_id));

  const months = Array.from(
    new Set(memoriesCache.map((m) => String(m.timestamp || '').slice(0, 7)).filter((s) => /^\d{4}-\d{2}$/.test(s))),
  ).sort((a, b) => b.localeCompare(a));
  const timeSel = $select('ask-time-filter');
  const prevTime = timeSel.value;
  timeSel.innerHTML =
    `<option value="">Thời gian: Tất cả</option>` +
    months.map((m) => `<option value="${esc(m)}">Tháng ${m.slice(5)}/${m.slice(0, 4)}</option>`).join('');
  if (prevTime) timeSel.value = prevTime;

  renderAskRecent(docsError, memsError);
}

const recentNote = (html: string) => `<div class="card card-pad" style="text-align:center;color:var(--ink-muted);font-size:13px;">${html}</div>`;

function renderAskRecent(docsError: string, memsError: string) {
  const recentDocsEl = $('ask-recent-docs');
  if (docsError) {
    recentDocsEl.innerHTML = recentNote(`Không thể tải tài liệu: ${esc(docsError)}`);
  } else if (!docsCache.length) {
    recentDocsEl.innerHTML = recentNote(
      `Chưa có tài liệu nào. <a class="btn btn-ghost btn-sm" id="btn-empty-upload-doc" href="${links.index()}" style="color:var(--accent);">Tải tài liệu lên →</a>`,
    );
  } else {
    recentDocsEl.innerHTML = docsCache
      .slice(0, 4)
      .map((d) => {
        const chunks = d.latest_run?.chunk_count || 0;
        const st = d.latest_run?.status === 'completed' ? `${chunks} đoạn · Sẵn sàng` : d.latest_run?.status === 'processing' ? 'Đang xử lý…' : 'Chưa xử lý';
        return `
          <a class="recent-item" href="${esc(links.doc(d.id, { v: d.version }))}">
            <div style="min-width:0;">
              <div class="recent-item-title">📄 ${esc(d.filename)}</div>
              <div class="recent-item-meta">${esc(st)} ${d.updated_ts ? '· ' + formatRelativeTime(d.updated_ts) : ''}</div>
            </div>
            <span class="doc-ext">${esc(d.extension || 'txt')}</span>
          </a>
        `;
      })
      .join('');
  }

  const recentMemEl = $('ask-recent-memories');
  if (memsError) {
    recentMemEl.innerHTML = recentNote(`Không thể tải ký ức: ${esc(memsError)}`);
  } else if (!memoriesCache.length) {
    recentMemEl.innerHTML = recentNote(
      `Chưa có ký ức nào. <a class="btn btn-ghost btn-sm" id="btn-empty-add-mem" href="${links.memory()}" style="color:var(--accent);">Ghi nhớ điều đầu tiên →</a>`,
    );
  } else {
    recentMemEl.innerHTML = memoriesCache
      .slice(0, 4)
      .map((m) => {
        const preview = String(m.content || '').length > 110 ? String(m.content).slice(0, 108) + '…' : String(m.content || '');
        return `
          <a class="recent-item" href="${links.memory()}">
            <div style="min-width:0;">
              <div class="recent-item-title">🧠 ${esc(preview)}</div>
              <div class="recent-item-meta">${esc(m.session_id || 'default')} · ${formatRelativeTime(m.timestamp)}</div>
            </div>
          </a>
        `;
      })
      .join('');
  }
}

/** The address of the search described by the box and filters. */
function searchHref(): string {
  return links.ask({
    q: $input('ask-input').value.trim(),
    phamVi: SCOPE_PARAM[askScope],
    tep: $select('ask-doc-filter').value,
    bank: $select('ask-bank-filter').value,
  });
}

/** A filter changed: refresh the results in place. */
function applyFilters() {
  if ($input('ask-input').value.trim()) navigate(searchHref(), { replace: true });
}

function setScope(scope: Scope) {
  askScope = scope;
  document.querySelectorAll<HTMLElement>('[data-ask-scope]').forEach((b) => b.classList.toggle('is-active', b.dataset.askScope === scope));
}

async function runAskSearch(seq: number) {
  const q = $input('ask-input').value.trim();
  const params = new URLSearchParams({
    q,
    scope: askScope,
    // Outside developer mode the server uses /settings/features.
    ...(isDevMode() && {
      doc_mode: $select('ask-dev-doc-mode').value,
      memory_strategy: $select('ask-dev-mem-strategy').value,
    }),
    limit: '15',
  });
  const docId = $select('ask-doc-filter').value;
  if (docId) params.set('document_id', docId);
  const tb = $select('ask-time-filter').value;
  if (tb) params.set('temporal_bucket', tb);
  const mime = $select('ask-type-filter').value;
  const tag = $select('ask-tag-filter').value;
  const bank = $select('ask-bank-filter').value;
  if (mime) params.set('mime_type', mime);
  if (tag) params.set('tag', tag);
  if (bank) params.set('bank_id', bank);
  // Memories have no file type or document tag, so these filters leave documents only.
  if ((mime || tag) && askScope === 'all') params.set('scope', 'documents');

  $('ask-results-summary').textContent = 'Đang tìm kiếm…';
  $('ask-results-list').innerHTML = '';

  try {
    const data = await apiFetch(`/knowledge/search?${params.toString()}`);
    if (seq === showSeq) renderAskResults(data, q);
  } catch (err: any) {
    if (seq === showSeq) $('ask-results-summary').textContent = `Không thể tìm kiếm: ${err.message}`;
  }
}

function showResultsArea(on: boolean) {
  $('ask-hero').classList.toggle('has-results', on);
  $('ask-idle').hidden = on;
  $('ask-results-wrap').hidden = !on;
}

function renderAskResults(data: any, query: string) {
  const unified: any[] = [];
  for (const d of data.documents || []) {
    unified.push({ kind: 'document', key: `doc:${d.chunk.id}`, score: Number(d.score || 0), raw: d });
  }
  for (const m of data.memories || []) {
    unified.push({ kind: 'memory', key: `mem:${m.record.id}`, score: Number(m.score || 0), raw: m });
  }
  unified.sort((a, b) => b.score - a.score);

  const summary = $('ask-results-summary');
  const list = $('ask-results-list');

  if (!unified.length) {
    summary.textContent = `0 kết quả cho “${query}”`;
    list.innerHTML = `
      <div class="card empty-state">
        <div class="empty-title">Không tìm thấy kết quả phù hợp</div>
        <p class="empty-sub">Thử từ khóa ngắn hơn, bỏ bộ lọc thời gian/tài liệu, hoặc tải thêm tài liệu mới.</p>
      </div>
    `;
    return;
  }

  summary.textContent = `Tìm thấy ${unified.length} kết quả liên quan (${data.latency_ms} ms)`;
  const maxScore = Math.max(...unified.map((u) => u.score), 0.001);

  list.innerHTML = unified
    .map((item) => {
      const selected = askSelectedKey === item.key ? 'is-selected' : '';
      if (item.kind === 'document') {
        const d = item.raw;
        const metaParts = [d.filename];
        if (d.heading) metaParts.push(d.heading);
        if (d.page != null) metaParts.push(`Trang ${d.page}`);
        const text = String(d.chunk.text || '');
        const snippet = text.length > 320 ? text.slice(0, 318) + '…' : text;
        const ents = (d.entities || [])
          .slice(0, 5)
          .map((e: any) => `<span class="tag-pill">${esc(e.name)}</span>`)
          .join('');
        return `
          <button type="button" class="result-card ${selected}" data-res-key="${esc(item.key)}">
            <div class="result-top">
              <span class="result-source"><span class="source-icon-doc">📄</span> ${esc(metaParts.join(' · '))}</span>
              ${relevanceBarsHtml(item.score, maxScore)}
            </div>
            <p class="result-excerpt">${highlightText(snippet, query)}</p>
            ${ents ? `<div class="result-footer">${ents}</div>` : ''}
          </button>
        `;
      }
      const rec = item.raw.record;
      const dateLabel = String(rec.timestamp || '').slice(0, 10);
      const text = String(rec.content || '');
      const snippet = text.length > 320 ? text.slice(0, 318) + '…' : text;
      const ents = (rec.entities || [])
        .slice(0, 5)
        .map((e: any) => `<span class="tag-pill">${esc(e.name)}</span>`)
        .join('');
      return `
        <button type="button" class="result-card ${selected}" data-res-key="${esc(item.key)}">
          <div class="result-top">
            <span class="result-source"><span class="source-icon-mem">🧠</span> Ký ức · ${esc(dateLabel)} · ${esc(rec.session_id || 'default')}</span>
            ${relevanceBarsHtml(item.score, maxScore)}
          </div>
          <p class="result-excerpt">${highlightText(snippet, query)}</p>
          ${ents ? `<div class="result-footer">${ents}</div>` : ''}
        </button>
      `;
    })
    .join('');

  list.querySelectorAll<HTMLButtonElement>('.result-card').forEach((btn) => {
    btn.addEventListener('click', () => {
      const key = btn.dataset.resKey!;
      askSelectedKey = key;
      list.querySelectorAll('.result-card').forEach((c) => c.classList.toggle('is-selected', (c as HTMLElement).dataset.resKey === key));
      const found = unified.find((u) => u.key === key);
      if (found) openReadingDrawer(found, query);
    });
  });
}

function openReadingDrawer(item: any, query: string) {
  const titleEl = $('drawer-title');
  const subEl = $('drawer-subtitle');
  const bodyEl = $('drawer-body');

  if (item.kind === 'document') {
    const d = item.raw;
    titleEl.textContent = d.filename;
    const subParts: string[] = [];
    if (d.heading) subParts.push(d.heading);
    if (d.page != null) subParts.push(`Trang ${d.page}`);
    if (d.chunk_index != null) subParts.push(`Đoạn #${d.chunk_index + 1}`);
    subEl.textContent = subParts.join(' · ') || 'Đoạn trích từ tài liệu';

    const prevHtml = d.adjacent?.prev_text
      ? `<div class="drawer-adjacent"><div class="drawer-adjacent-label">Đoạn trước</div>${esc(d.adjacent.prev_text)}</div>`
      : '';
    const nextHtml = d.adjacent?.next_text
      ? `<div class="drawer-adjacent"><div class="drawer-adjacent-label">Đoạn tiếp theo</div>${esc(d.adjacent.next_text)}</div>`
      : '';
    const entHtml = (d.entities || []).length
      ? `<div>
           <div class="aside-title">Thực thể trong đoạn</div>
           <div style="display:flex;flex-wrap:wrap;gap:6px;">
             ${d.entities.map((e: any) => `<button type="button" class="entity-chip" data-jump-entity="${esc(e.id)}">${esc(e.name)}</button>`).join('')}
           </div>
         </div>`
      : '';
    const docHref = links.doc(d.chunk.document_id, { v: d.chunk.version, doan: d.chunk_index ?? undefined });

    bodyEl.innerHTML = `
      ${prevHtml}
      <div class="drawer-passage">${highlightText(d.chunk.text, query)}</div>
      ${nextHtml}
      ${entHtml}
      <div style="display:flex;flex-wrap:wrap;gap:8px;padding-top:10px;border-top:1px solid var(--border);">
        <a class="btn btn-primary btn-sm" id="btn-drawer-open-doc" href="${esc(docHref)}">Đọc toàn bộ tài liệu</a>
        ${citationLinks(d.chunk, d.chunk.page_start ?? d.page)}
        <a class="btn btn-sm" href="${esc(sourceHref(d.chunk.document_id, d.chunk.version, true))}" download="${esc(d.filename)}" data-source-link>Tải tệp gốc</a>
      </div>
    `;
  } else {
    const rec = item.raw.record;
    titleEl.textContent = `Ký ức · ${String(rec.timestamp || '').slice(0, 10)}`;
    subEl.textContent = `Phiên: ${rec.session_id || 'default'}`;
    const entHtml = (rec.entities || []).length
      ? `<div>
           <div class="aside-title">Thực thể liên quan</div>
           <div style="display:flex;flex-wrap:wrap;gap:6px;">
             ${rec.entities.map((e: any) => `<button type="button" class="entity-chip" data-jump-entity="${esc(e.normalized_name || e.name)}">${esc(e.name)}</button>`).join('')}
           </div>
         </div>`
      : '';
    const tagsHtml = (rec.tags || []).length
      ? `<div style="display:flex;flex-wrap:wrap;gap:6px;">${rec.tags.map((t: string) => `<span class="tag-pill">#${esc(t)}</span>`).join('')}</div>`
      : '';

    bodyEl.innerHTML = `
      <div class="drawer-passage">${highlightText(rec.content, query)}</div>
      ${tagsHtml}
      ${entHtml}
      <div style="padding-top:10px;border-top:1px solid var(--border);">
        <a class="btn btn-sm" id="btn-drawer-open-mem" href="${links.memory()}">Xem trong dòng thời gian Ký ức</a>
      </div>
    `;
  }

  bodyEl.querySelectorAll<HTMLButtonElement>('[data-jump-entity]').forEach((btn) => {
    btn.addEventListener('click', () => navigate(links.explore('do-thi', btn.dataset.jumpEntity!)));
  });

  $('drawer-backdrop').hidden = false;
  $('reading-drawer').hidden = false;
}

function closeDrawer() {
  $('drawer-backdrop').hidden = true;
  $('reading-drawer').hidden = true;
}

export function init() {
  $('ask-form').addEventListener('submit', (ev) => {
    ev.preventDefault();
    navigate($input('ask-input').value.trim() ? searchHref() : links.ask());
  });

  document.querySelectorAll<HTMLButtonElement>('[data-ask-scope]').forEach((btn) => {
    btn.addEventListener('click', () => {
      setScope(btn.dataset.askScope as Scope);
      applyFilters();
    });
  });
  for (const id of ['ask-time-filter', 'ask-doc-filter', 'ask-type-filter', 'ask-tag-filter', 'ask-bank-filter', 'ask-dev-doc-mode', 'ask-dev-mem-strategy']) {
    $(id).addEventListener('change', applyFilters);
  }

  $('btn-clear-ask').addEventListener('click', () => navigate(links.ask()));
  $('btn-close-drawer').addEventListener('click', closeDrawer);
  $('drawer-backdrop').addEventListener('click', closeDrawer);
  window.addEventListener('keydown', (ev) => {
    if (ev.key === 'Escape') closeDrawer();
  });
}

export async function show(route: Route) {
  const seq = ++showSeq;
  const q = route.query.get('q')?.trim() ?? '';
  const scope = route.query.get('pham-vi');
  const tep = route.query.get('tep') ?? '';
  const bank = route.query.get('bank') ?? '';

  closeDrawer();
  askSelectedKey = '';
  $('ask-dev-controls').hidden = !isDevMode();
  $input('ask-input').value = q;
  if (q || scope) setScope(scope === 'tep' ? 'documents' : scope === 'ky-uc' ? 'memory' : 'all');
  showResultsArea(Boolean(q));
  if (q) {
    $('ask-results-summary').textContent = 'Đang tìm kiếm…';
    $('ask-results-list').innerHTML = '';
  }

  await loadAskIdleData(); // fills the filter options the address may refer to
  if (seq !== showSeq) return;
  for (const [id, value] of [['ask-doc-filter', tep], ['ask-bank-filter', bank]]) {
    if (!q && !value) continue;
    setSelectValue($select(id), value);
    if (value) $select(id).hidden = false;
  }
  if (q) await runAskSearch(seq);
}

export function hide() {
  showSeq++;
  closeDrawer();
}
