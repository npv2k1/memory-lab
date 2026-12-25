/** Reading view of one document: #/chi-muc/{docId}?v=&doan= */
import { apiBase, apiFetch, sourceHref } from '../core/api';
import { $, esc } from '../core/dom';
import { formatBytes } from '../core/format';
import { links, navigate, type Route } from '../core/router';
import { isDevMode } from '../core/store';
import type { DocumentRecord } from '../core/types';
import { askReprocessOptions } from '../reprocess';
import { startProcessing } from '../runs';
import { citationLinks } from '../ui/citationLinks';

let current: { id: string; version: string; filename: string } | null = null;
let showSeq = 0;

/** Links without ?v= open the version the document list shows. */
async function latestVersion(docId: string): Promise<string> {
  const found = (await apiFetch<DocumentRecord[]>('/documents')).find((d) => d.id === docId);
  if (!found) throw new Error('Không tìm thấy tài liệu');
  return found.version;
}

function clear() {
  current = null;
  $('doc-detail-title').textContent = 'Đang tải tài liệu…';
  for (const id of ['doc-detail-meta', 'doc-detail-links', 'doc-detail-toc', 'doc-detail-topics', 'doc-detail-entities', 'doc-detail-chunks', 'doc-detail-dev-meta']) {
    $(id).innerHTML = '';
  }
  $('doc-detail-dev-bar').hidden = true;
  $<HTMLAnchorElement>('doc-detail-download').hidden = true;
}

async function openDocumentDetail(docId: string, wanted: string, chunkIndex: string | null) {
  const seq = ++showSeq;
  clear();

  try {
    const version = wanted || (await latestVersion(docId));
    const detail = await apiFetch(`/documents/${encodeURIComponent(docId)}/versions/${encodeURIComponent(version)}/detail`);
    if (seq !== showSeq) return;
    const doc = detail.document;
    current = { id: doc.id, version: doc.version, filename: doc.filename };

    $('doc-detail-title').textContent = doc.filename;
    const statusText = detail.latest_run?.status === 'completed' ? '✓ Sẵn sàng' : 'Chưa xử lý xong';
    $('doc-detail-meta').textContent = `${detail.chunks.length} đoạn · ${formatBytes(doc.size_bytes)} · ${statusText}`;

    const dl = $<HTMLAnchorElement>('doc-detail-download');
    dl.hidden = false;
    dl.href = `${apiBase()}${doc.source_url}?download=true`;
    dl.download = doc.filename;

    $('doc-detail-links').innerHTML = citationLinks({ ...doc, document_id: doc.id }, null);

    // Dev metadata bar
    $('doc-detail-dev-bar').hidden = !isDevMode();
    $('doc-detail-dev-meta').textContent = `doc:${doc.id.slice(0, 10)} · sha:${doc.content_hash.slice(0, 10)}${detail.latest_run?.pipeline_run_id ? ' · run:' + detail.latest_run.pipeline_run_id.slice(0, 12) : ''}`;

    renderAside(detail);
    renderChunks(detail);
    if (chunkIndex !== null) document.getElementById(`doc-chunk-${chunkIndex}`)?.scrollIntoView({ block: 'start' });
  } catch (err: any) {
    if (seq !== showSeq) return;
    $('doc-detail-title').textContent = 'Chi tiết tài liệu';
    $('doc-detail-chunks').innerHTML = `<div class="card empty-state"><div class="empty-title">Không thể mở tài liệu</div><p class="empty-sub">${esc(err.message)}</p></div>`;
  }
}

function renderAside(detail: any) {
  const muted = (text: string) => `<span style="font-size:12.5px;color:var(--ink-muted);">${text}</span>`;

  const tocEl = $('doc-detail-toc');
  tocEl.innerHTML = detail.toc?.length
    ? detail.toc
        .map((item: any) => `<button type="button" class="toc-link" data-scroll-chunk="${item.chunk_index}">${esc(item.heading)}</button>`)
        .join('')
    : muted('Tài liệu không có tiêu đề mục lục.');
  tocEl.querySelectorAll<HTMLButtonElement>('[data-scroll-chunk]').forEach((btn) => {
    btn.addEventListener('click', () => {
      document.getElementById(`doc-chunk-${btn.dataset.scrollChunk}`)?.scrollIntoView({ behavior: 'smooth', block: 'start' });
    });
  });

  $('doc-detail-topics').innerHTML = detail.topics?.length
    ? detail.topics.map((t: string) => `<span class="tag-pill">${esc(t)}</span>`).join('')
    : muted('Chưa trích xuất chủ đề.');

  const entsEl = $('doc-detail-entities');
  entsEl.innerHTML = detail.top_entities?.length
    ? detail.top_entities
        .map((e: any) => `<button type="button" class="entity-chip" data-jump-entity="${esc(e.id)}">${esc(e.name)} <span style="opacity:.65">(${e.mentions})</span></button>`)
        .join('')
    : muted('Chưa có thực thể nổi bật.');
  entsEl.querySelectorAll<HTMLButtonElement>('[data-jump-entity]').forEach((btn) => {
    btn.addEventListener('click', () => navigate(links.explore('do-thi', btn.dataset.jumpEntity!)));
  });
}

function renderChunks({ document: doc, chunks }: any) {
  const chunksEl = $('doc-detail-chunks');
  if (!chunks?.length) {
    chunksEl.innerHTML = `<div class="card empty-state"><div class="empty-title">Tài liệu chưa có đoạn văn nào</div><p class="empty-sub">Hãy bấm “Xử lý lại” để hệ thống đọc và tách đoạn cho tài liệu này.</p></div>`;
    return;
  }
  chunksEl.innerHTML = chunks
    .map(
      (c: any) => `
      <article class="prose-chunk" id="doc-chunk-${c.index}">
        <div class="prose-chunk-head">
          <span class="prose-chunk-heading">${esc(c.heading || `Đoạn ${c.index + 1}`)}</span>
          ${
            c.page != null && doc.mime_type === 'application/pdf'
              ? `<a href="${esc(sourceHref(doc.id, doc.version))}#page=${c.page}" target="_blank" rel="noopener" data-source-link>Mở trang ${c.page}</a>`
              : `<span>${c.page != null ? `Trang ${c.page}` : `#${c.index + 1}`}</span>`
          }
        </div>
        <div class="prose-chunk-body">${esc(c.text)}</div>
      </article>
    `,
    )
    .join('');
}

export function init() {
  $('doc-detail-reprocess').addEventListener('click', async () => {
    const target = current;
    if (!target) return;
    const config = await askReprocessOptions(target.filename);
    if (!config) return;
    navigate(links.index()); // progress is shown in the list
    startProcessing(target.id, target.version, target.filename, config);
  });
}

export function show(route: Route) {
  openDocumentDetail(route.docId!, route.query.get('v') ?? '', route.query.get('doan'));
}

export function hide() {
  showSeq++;
}
