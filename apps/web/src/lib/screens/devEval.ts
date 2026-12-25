import { apiFetch, jsonBody } from '../core/api';
import { $, $input, $select, esc } from '../core/dom';
import type { Route } from '../core/router';
import { toast } from '../ui/toast';

async function loadDevEval() {
  try {
    const [datasets, reports] = await Promise.all([apiFetch('/experiments/datasets'), apiFetch('/experiments/reports')]);
    $select('eval-run-dataset').innerHTML = datasets.length
      ? datasets.map((d: any) => `<option value="${esc(d.id)}">${esc(d.name)} (${d.cases?.length || 0} câu hỏi)</option>`).join('')
      : `<option value="">Chưa có dataset</option>`;

    const repWrap = $('eval-reports-list');
    if (!reports.length) {
      repWrap.innerHTML = `<div style="color:var(--ink-muted);font-size:13px;">Chưa có báo cáo đánh giá nào.</div>`;
      return;
    }
    repWrap.innerHTML = reports
      .map(
        (r: any) => `
          <label style="display:flex;align-items:center;justify-content:space-between;padding:8px 0;border-bottom:1px solid var(--border);gap:10px;">
            <span style="display:flex;align-items:center;gap:8px;">
              <input type="checkbox" class="eval-rep-check" value="${esc(r.id)}" />
              <strong>${esc(r.name)}</strong>
              <span class="tag-pill">${esc(r.target)} · ${esc(r.search_mode)}</span>
            </span>
            <span style="font-family:var(--font-mono);font-size:12px;">Recall@K: ${Number(r.metrics?.recall_at_k || 0).toFixed(3)} · MRR: ${Number(r.metrics?.mrr || 0).toFixed(3)} · nDCG: ${Number(r.metrics?.ndcg_at_k || 0).toFixed(3)}</span>
          </label>
        `,
      )
      .join('');
  } catch (err: any) {
    toast(`Lỗi tải Eval: ${err.message}`, 'err');
  }
}

const casesField = () => $<HTMLTextAreaElement>('eval-ds-cases');

export function init() {
  $('btn-eval-sample').addEventListener('click', () => {
    casesField().value = JSON.stringify(
      [
        { query: 'PostgreSQL Qdrant', relevant_substrings: ['PostgreSQL'] },
        { query: 'Memory Lab', relevant_substrings: ['Memory Lab'] },
      ],
      null,
      2,
    );
  });

  $('eval-dataset-form').addEventListener('submit', async (ev) => {
    ev.preventDefault();
    try {
      const cases = JSON.parse(casesField().value);
      await apiFetch('/experiments/datasets', jsonBody('POST', { name: $input('eval-ds-name').value.trim(), description: '', cases }));
      toast('Đã tạo dataset đánh giá', 'ok');
      loadDevEval();
    } catch (err: any) {
      toast(`Lỗi: ${err.message}`, 'err');
    }
  });

  $('eval-run-form').addEventListener('submit', async (ev) => {
    ev.preventDefault();
    try {
      await apiFetch(
        '/experiments/run',
        jsonBody('POST', {
          name: $input('eval-run-name').value.trim(),
          dataset_id: $select('eval-run-dataset').value,
          target: $select('eval-run-target').value,
          k: 5,
          search_mode: $select('eval-run-mode').value,
        }),
      );
      toast('Đã hoàn tất chạy benchmark', 'ok');
      loadDevEval();
    } catch (err: any) {
      toast(`Lỗi: ${err.message}`, 'err');
    }
  });

  $('btn-eval-compare').addEventListener('click', async () => {
    const ids = Array.from(document.querySelectorAll<HTMLInputElement>('.eval-rep-check:checked')).map((c) => c.value);
    if (!ids.length) return toast('Chọn ít nhất 1 báo cáo để so sánh', 'err');
    try {
      const data = await apiFetch(`/experiments/compare?ids=${encodeURIComponent(ids.join(','))}`);
      $('eval-compare-out').innerHTML = `<pre class="code-box">${esc(JSON.stringify(data, null, 2))}</pre>`;
    } catch (err: any) {
      toast(`Lỗi so sánh: ${err.message}`, 'err');
    }
  });
}

export function show(_route: Route) {
  loadDevEval();
}

export function hide() {}
