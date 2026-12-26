import { apiFetch, jsonBody, onIdentityChange } from '../core/api';
import { $, $input, $select, esc } from '../core/dom';
import type { Route } from '../core/router';
import { restoreScroll } from '../core/scroll';
import { emptyState, skeleton } from '../ui/states';
import { toast } from '../ui/toast';
import { canWrite, showError } from './devCommon';

let seq = 0;
let scrollPending = false;

/** The scroll position is put back once per visit, after the reports are in the page. */
function rendered() {
  if (!scrollPending) return;
  scrollPending = false;
  restoreScroll();
}

const casesField = () => $<HTMLTextAreaElement>('eval-ds-cases');
const messageOf = (err: unknown) => (err as Error).message;
const score = (value: unknown) => Number(value || 0).toFixed(3);

function reportRow(r: any): string {
  return `<label class="ml-row ml-dev__report">
    <input type="checkbox" class="ds-checkbox eval-rep-check" value="${esc(r.id)}" />
    <span class="ml-dev__report-name"><strong class="ds-text-body-em">${esc(r.name)}</strong>
      <span class="ds-badge ds-badge--neutral">${esc([r.target, r.config_snapshot?.search_mode ?? r.search_mode].filter(Boolean).join(' · '))}</span></span>
    <span class="ml-code ds-fg-secondary">Recall@K: ${score(r.metrics?.recall_at_k)} · MRR: ${score(r.metrics?.mrr)} · nDCG: ${score(r.metrics?.ndcg_at_k)}</span>
  </label>`;
}

async function loadEval() {
  const mine = ++seq;
  const reportsBox = $('eval-reports-list');
  if (!reportsBox.querySelector('.ml-dev__report')) reportsBox.innerHTML = skeleton(2);
  try {
    const [datasets, reports, writable] = await Promise.all([apiFetch('/experiments/datasets'), apiFetch('/experiments/reports'), canWrite()]);
    if (mine !== seq) return;

    const select = $select('eval-run-dataset');
    const chosen = select.value;
    select.innerHTML = datasets.length
      ? datasets.map((d: any) => `<option value="${esc(d.id)}">${esc(d.name)} (${esc(d.cases?.length || 0)} câu hỏi)</option>`).join('')
      : '<option value="">Chưa có dataset</option>';
    if (datasets.some((d: any) => d.id === chosen)) select.value = chosen;

    document.querySelectorAll<HTMLButtonElement>('#screen-dev-eval form button').forEach((btn) => (btn.disabled = !writable));
    $('btn-eval-compare').hidden = !reports.length;
    reportsBox.innerHTML = reports.length
      ? reports.map(reportRow).join('')
      : emptyState({ title: 'Chưa có báo cáo đánh giá nào', description: 'Tạo một bộ dữ liệu rồi chạy benchmark.', iconName: 'list' });
    rendered();
  } catch (err) {
    if (mine !== seq) return;
    $('btn-eval-compare').hidden = true;
    showError(reportsBox, 'Không tải được dữ liệu đánh giá', err, loadEval);
    rendered();
  }
}

/** Run a form's request with its submit button locked: a benchmark can take a while. */
async function submit(form: HTMLElement, busyLabel: string, request: () => Promise<unknown>, done: string) {
  const button = form.querySelector<HTMLButtonElement>('button[type="submit"]')!;
  const label = button.textContent;
  button.disabled = true;
  button.textContent = busyLabel;
  try {
    await request();
    toast(done, 'ok');
    loadEval();
  } catch (err) {
    toast(`Lỗi: ${messageOf(err)}`, 'err');
  }
  button.disabled = false;
  button.textContent = label;
}

async function compare() {
  const ids = Array.from(document.querySelectorAll<HTMLInputElement>('.eval-rep-check:checked')).map((c) => c.value);
  if (!ids.length) return toast('Chọn ít nhất 1 báo cáo để so sánh', 'err');
  try {
    const data = await apiFetch(`/experiments/compare?ids=${encodeURIComponent(ids.join(','))}`);
    $('eval-compare-out').innerHTML = `<pre class="ml-code ml-dev__code ml-dev__compare" tabindex="0" aria-label="Kết quả so sánh">${esc(JSON.stringify(data, null, 2))}</pre>`;
  } catch (err) {
    toast(`Lỗi so sánh: ${messageOf(err)}`, 'err');
  }
}

export function init() {
  onIdentityChange(() => {
    seq++;
    for (const id of ['eval-reports-list', 'eval-compare-out', 'eval-run-dataset']) $(id).replaceChildren();
    $('btn-eval-compare').hidden = true;
    if (!$('screen-dev-eval').hidden) loadEval();
  });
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

  $('eval-dataset-form').addEventListener('submit', (ev) => {
    ev.preventDefault();
    let cases: unknown;
    try {
      cases = JSON.parse(casesField().value);
    } catch (err) {
      return toast(`Câu hỏi không phải JSON hợp lệ: ${messageOf(err)}`, 'err');
    }
    const body = { name: $input('eval-ds-name').value.trim(), description: '', cases };
    submit($('eval-dataset-form'), 'Đang tạo…', () => apiFetch('/experiments/datasets', jsonBody('POST', body)), 'Đã tạo dataset đánh giá');
  });

  $('eval-run-form').addEventListener('submit', (ev) => {
    ev.preventDefault();
    const body = {
      name: $input('eval-run-name').value.trim(),
      dataset_id: $select('eval-run-dataset').value,
      target: $select('eval-run-target').value,
      k: 5,
      search_mode: $select('eval-run-mode').value,
    };
    submit($('eval-run-form'), 'Đang chạy…', () => apiFetch('/experiments/run', jsonBody('POST', body)), 'Đã hoàn tất chạy benchmark');
  });

  $('btn-eval-compare').addEventListener('click', compare);
}

export function show(_route: Route) {
  $('eval-compare-out').replaceChildren();
  scrollPending = true;
  loadEval();
}

export function hide() {
  scrollPending = false;
  seq++;
}
