import { apiFetch, jsonBody, onIdentityChange } from '../core/api';
import { $, esc } from '../core/dom';
import type { Route } from '../core/router';
import { restoreScroll } from '../core/scroll';
import { emptyState, skeleton } from '../ui/states';
import { toast } from '../ui/toast';
import { canWrite, showError } from './devCommon';

const ARTIFACTS = ['manifest', 'normalized', 'chunks', 'enriched'];
const HINT = 'Bấm vào manifest / normalized / chunks / enriched ở danh sách phiên chạy.';

let listSeq = 0;
let artifactSeq = 0;
let shown: { run: string; art: string } | null = null;
let scrollPending = false;

/** The scroll position is put back once per visit, after the list is in the page. */
function rendered() {
  if (!scrollPending) return;
  scrollPending = false;
  restoreScroll();
}

function markShown() {
  document.querySelectorAll<HTMLButtonElement>('#dev-runs-list [data-view-art]').forEach((btn) => {
    btn.setAttribute('aria-pressed', String(btn.dataset.viewArt === shown?.run && btn.dataset.artName === shown?.art));
  });
}

function clearViewer() {
  artifactSeq++;
  shown = null;
  $('dev-artifact-title').textContent = 'Chọn một artifact để kiểm tra';
  $('dev-artifact-meta').textContent = '';
  $('dev-artifact-viewer').textContent = HINT;
}

function runCard(run: any, filename: string, writable: boolean): string {
  const id = esc(run.pipeline_run_id);
  // "card" is the hook the browser tests and the demo capture use to find a run.
  return `<article class="ml-group ml-dev__run card">
    <div class="ml-dev__run-head">
      <div class="ml-dev__run-title">
        <strong class="ds-text-body-em" title="${esc(filename)}">${esc(filename)}</strong>
        <span class="ml-code ds-fg-secondary">run:${esc(String(run.pipeline_run_id).slice(0, 12))} · ${esc(run.status)} · ${esc(run.chunk_count ?? 0)} chunks</span>
      </div>
      <span class="ds-badge ds-badge--neutral">${esc(run.config?.parser || '')}/${esc(run.config?.chunker || '')}</span>
    </div>
    <div class="ml-dev__run-arts">
      ${ARTIFACTS.map((art) => `<button type="button" class="ml-pill-btn" aria-pressed="false" data-view-art="${id}" data-art-name="${art}">${art}</button>`).join('')}
      ${writable ? `<button type="button" class="ds-btn ds-btn--destructive ds-btn--sm" data-inv-run="${id}">Invalidate parse</button>` : ''}
    </div>
  </article>`;
}

async function loadRuns() {
  const mine = ++listSeq;
  const list = $('dev-runs-list');
  if (!list.querySelector('.ml-dev__run')) list.innerHTML = skeleton(3);
  try {
    const [runs, docs, writable] = await Promise.all([apiFetch('/runs'), apiFetch('/documents'), canWrite()]);
    if (mine !== listSeq) return;
    if (shown && !runs.some((r: any) => r.pipeline_run_id === shown!.run)) clearViewer();
    if (!runs.length) {
      list.innerHTML = emptyState({ title: 'Chưa có pipeline run nào', description: 'Xử lý một tài liệu để thấy các giai đoạn của nó ở đây.', iconName: 'list' });
      return rendered();
    }
    const names = new Map<string, string>(docs.map((d: any) => [`${d.id}:${d.version}`, d.filename]));
    list.innerHTML = [...runs]
      .reverse()
      .map((r: any) => runCard(r, names.get(`${r.document_id}:${r.version}`) || `doc:${String(r.document_id || '').slice(0, 8)}`, writable))
      .join('');
    markShown();
    rendered();
  } catch (err) {
    if (mine !== listSeq) return;
    showError(list, 'Không tải được danh sách phiên chạy', err, loadRuns);
    rendered();
  }
}

async function showArtifact(run: string, art: string) {
  const mine = ++artifactSeq;
  shown = { run, art };
  markShown();
  const viewer = $('dev-artifact-viewer');
  $('dev-artifact-title').textContent = `${art}.json`;
  $('dev-artifact-meta').textContent = `run:${run.slice(0, 12)}`;
  viewer.textContent = 'Đang tải…';
  // Stacked on a narrow screen, the viewer sits below the list.
  viewer.scrollIntoView({ block: 'nearest' });
  try {
    const payload = await apiFetch(`/runs/${encodeURIComponent(run)}/${art}`);
    if (mine === artifactSeq) viewer.textContent = JSON.stringify(payload, null, 2);
  } catch (err) {
    if (mine === artifactSeq) viewer.textContent = `Lỗi: ${(err as Error).message}`;
  }
}

async function invalidate(button: HTMLButtonElement) {
  button.disabled = true;
  try {
    await apiFetch(`/runs/${encodeURIComponent(button.dataset.invRun!)}/invalidate`, jsonBody('POST', { stages: ['parse'] }));
    toast('Đã invalidate stage parse', 'ok');
    loadRuns();
  } catch (err) {
    toast(`Lỗi: ${(err as Error).message}`, 'err');
    button.disabled = false;
  }
}

export function init() {
  onIdentityChange(() => {
    listSeq++;
    clearViewer();
    $('dev-runs-list').replaceChildren();
    if (!$('screen-dev-pipeline').hidden) loadRuns();
  });
  $('btn-dev-refresh-runs').addEventListener('click', loadRuns);
  $('dev-runs-list').addEventListener('click', (ev) => {
    const button = (ev.target as Element).closest('button');
    if (!button) return;
    if (button.dataset.viewArt) showArtifact(button.dataset.viewArt, button.dataset.artName!);
    else if (button.dataset.invRun) invalidate(button);
  });
}

export function show(_route: Route) {
  scrollPending = true;
  loadRuns();
}

export function hide() {
  scrollPending = false;
  listSeq++;
}
