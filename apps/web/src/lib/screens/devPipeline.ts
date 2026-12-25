import { apiFetch, jsonBody } from '../core/api';
import { $, esc } from '../core/dom';
import type { Route } from '../core/router';
import { toast } from '../ui/toast';

async function loadDevPipelineRuns() {
  const list = $('dev-runs-list');
  try {
    const [runs, docs] = await Promise.all([apiFetch('/runs'), apiFetch('/documents')]);
    const docNameMap = new Map<string, string>(docs.map((d: any) => [`${d.id}:${d.version}`, d.filename]));
    if (!runs.length) {
      list.innerHTML = `<div class="card empty-state"><div class="empty-title">Chưa có pipeline run nào</div></div>`;
      return;
    }
    list.innerHTML = runs
      .reverse()
      .map((r: any) => {
        const fname = docNameMap.get(`${r.document_id}:${r.version}`) || `doc:${String(r.document_id || '').slice(0, 8)}`;
        return `
          <div class="card card-pad" style="display:flex;flex-direction:column;gap:8px;">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
              <div>
                <strong>${esc(fname)}</strong>
                <div style="font-family:var(--font-mono);font-size:11.5px;color:var(--ink-muted);">run:${esc(String(r.pipeline_run_id).slice(0, 12))} · ${esc(r.status)} · ${r.chunk_count ?? 0} chunks</div>
              </div>
              <span class="tag-pill">${esc(r.config?.parser || '')}/${esc(r.config?.chunker || '')}</span>
            </div>
            <div style="display:flex;gap:6px;flex-wrap:wrap;">
              ${['manifest', 'normalized', 'chunks', 'enriched']
                .map((art) => `<button type="button" class="btn btn-sm" data-view-art="${esc(r.pipeline_run_id)}" data-art-name="${art}">${art}</button>`)
                .join('')}
              <button type="button" class="btn btn-sm btn-danger" data-inv-run="${esc(r.pipeline_run_id)}">Invalidate parse</button>
            </div>
          </div>
        `;
      })
      .join('');

    list.querySelectorAll<HTMLButtonElement>('[data-view-art]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const rid = btn.dataset.viewArt!;
        const art = btn.dataset.artName!;
        $('dev-artifact-title').textContent = `${art}.json`;
        $('dev-artifact-meta').textContent = `run:${rid.slice(0, 12)}`;
        try {
          const payload = await apiFetch(`/runs/${encodeURIComponent(rid)}/${art}`);
          $('dev-artifact-viewer').textContent = JSON.stringify(payload, null, 2);
        } catch (err: any) {
          $('dev-artifact-viewer').textContent = `Lỗi: ${err.message}`;
        }
      });
    });

    list.querySelectorAll<HTMLButtonElement>('[data-inv-run]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        try {
          await apiFetch(`/runs/${encodeURIComponent(btn.dataset.invRun!)}/invalidate`, jsonBody('POST', { stages: ['parse'] }));
          toast('Đã invalidate stage parse', 'ok');
          loadDevPipelineRuns();
        } catch (err: any) {
          toast(`Lỗi: ${err.message}`, 'err');
        }
      });
    });
  } catch (err: any) {
    list.innerHTML = `<div class="card empty-state"><div class="empty-title">${esc(err.message)}</div></div>`;
  }
}

export function init() {
  $('btn-dev-refresh-runs').addEventListener('click', loadDevPipelineRuns);
}

export function show(_route: Route) {
  loadDevPipelineRuns();
}

export function hide() {}
