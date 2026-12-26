import { apiFetch, onIdentityChange } from '../core/api';
import { $, $input, $select, esc } from '../core/dom';
import type { Route } from '../core/router';
import { restoreScroll } from '../core/scroll';
import { confirmDialog } from '../ui/dialog';
import { skeleton } from '../ui/states';
import { toast } from '../ui/toast';
import { canWrite, showError } from './devCommon';

const KIND_TONES: Record<string, string> = {
  http: 'blue', embedding: 'purple', qdrant: 'orange', memory: 'green', search: 'blue', mcp: 'purple',
};

let seq = 0;
let visible = false;
let timer: number | undefined;
let logsCache: any[] = [];
let scrollPending = false;

/** The scroll position is put back once per visit, after the rows are in the page. */
function rendered() {
  if (!scrollPending) return;
  scrollPending = false;
  restoreScroll();
}

function logSummary(e: any): string {
  const a = e.attrs || {};
  const parts: string[] = [];
  if (a.status_code) parts.push(`HTTP ${a.status_code}`);
  if (a.model) parts.push(a.model);
  if (a.batch_size) parts.push(`batch ${a.batch_size}`);
  if (a.dimension) parts.push(`dim ${a.dimension}`);
  if (a.collection) parts.push(a.collection);
  if (a.points) parts.push(`${a.points} pts`);
  if (a.hits !== undefined) parts.push(`${a.hits} hits`);
  if (a.strategy) parts.push(a.strategy);
  if (a.query) parts.push(`“${String(a.query).slice(0, 60)}”`);
  if (a.mcp_error) parts.push(`MCP: ${a.mcp_error}`);
  return parts.join(' · ');
}

async function loadActionLogs() {
  const params = new URLSearchParams({ limit: '500' });
  const kind = $select('logs-kind').value;
  const status = $select('logs-status').value;
  const q = $input('logs-q').value.trim();
  const rid = $input('logs-request-id').value.trim();
  if (kind) params.set('kind', kind);
  if (status) params.set('status', status);
  if (q) params.set('q', q);
  if (rid) params.set('request_id', rid);
  const tbody = $('logs-tbody');
  const mine = ++seq;
  if (!tbody.children.length) tbody.innerHTML = wholeRow(skeleton(4));
  try {
    const entries = await apiFetch(`/logs/actions?${params}`);
    if (mine !== seq) return;
    logsCache = entries;
    $('logs-meta').textContent = `${logsCache.length} bản ghi · ${logsCache.filter((e) => e.status === 'error').length} lỗi`;
    tbody.innerHTML = logsCache.length
      ? logsCache.map(logRow).join('')
      : wholeRow('<p class="ds-text-callout ds-fg-secondary">Chưa có action nào khớp bộ lọc.</p>');
    rendered();
  } catch (err) {
    if (mine !== seq) return;
    $('logs-meta').textContent = '';
    tbody.innerHTML = wholeRow('');
    showError(tbody.querySelector('td')!, 'Không tải được action log', err, loadActionLogs);
    rendered();
  }
}

const wholeRow = (html: string) => `<tr><td colspan="7">${html}</td></tr>`;

function logRow(e: any, i: number): string {
  const at = new Date(e.ts);
  const time = `${at.toLocaleTimeString('vi-VN', { hour12: false })}.${String(at.getMilliseconds()).padStart(3, '0')}`;
  const failed = e.status === 'error';
  return `<tr class="${failed ? 'is-error' : ''}">
    <td class="ml-code ml-dev__nowrap" title="${esc(e.ts)}">${esc(time)}</td>
    <td><span class="ds-badge ds-badge--${KIND_TONES[e.kind] ?? 'neutral'}">${esc(e.kind)}</span></td>
    <td class="ml-code">${esc(e.action)}</td>
    <td class="${failed ? 'ds-fg-red' : ''}">${esc(e.status)}</td>
    <td class="ml-code is-num">${esc(e.duration_ms ?? '')}</td>
    <td>${e.request_id ? `<button type="button" class="ds-btn ds-btn--ghost ds-btn--sm ml-code" data-log-rid="${esc(e.request_id)}" title="Lọc theo request_id này">${esc(e.request_id)}</button>` : ''}</td>
    <td class="ds-text-callout ml-dev__detail">
      ${e.error ? `<div class="ds-fg-red">${esc(e.error)}</div>` : ''}
      <div class="ds-fg-secondary">${esc(logSummary(e))}</div>
      <button type="button" class="ds-btn ds-btn--ghost ds-btn--sm" data-log-detail="${i}" aria-expanded="false">JSON</button>
      <pre class="ml-code ml-dev__code" data-log-pre="${i}" hidden></pre>
    </td>
  </tr>`;
}

function syncAutoRefresh() {
  window.clearInterval(timer);
  if (visible && $input('logs-auto').checked) timer = window.setInterval(loadActionLogs, 3000);
}

export function init() {
  onIdentityChange(() => {
    seq++;
    logsCache = [];
    $('logs-tbody').replaceChildren();
    $('logs-meta').textContent = '';
    $input('logs-request-id').value = '';
    if (visible) loadActionLogs();
  });
  $('logs-tbody').addEventListener('click', (ev) => {
    const target = ev.target as HTMLElement;
    const rid = target.closest<HTMLElement>('[data-log-rid]')?.dataset.logRid;
    if (rid) {
      $input('logs-request-id').value = rid;
      loadActionLogs();
      return;
    }
    const toggle = target.closest<HTMLElement>('[data-log-detail]');
    const idx = toggle?.dataset.logDetail;
    if (idx === undefined) return;
    const pre = document.querySelector<HTMLElement>(`[data-log-pre="${idx}"]`);
    if (!pre) return;
    pre.hidden = !pre.hidden;
    toggle!.setAttribute('aria-expanded', String(!pre.hidden));
    if (!pre.hidden) pre.textContent = JSON.stringify(logsCache[Number(idx)], null, 2);
  });
  ['logs-kind', 'logs-status'].forEach((id) => $(id).addEventListener('change', loadActionLogs));
  ['logs-q', 'logs-request-id'].forEach((id) =>
    $(id).addEventListener('keydown', (ev) => {
      if (ev.key === 'Enter') loadActionLogs();
    }),
  );
  $('btn-logs-refresh').addEventListener('click', loadActionLogs);
  $input('logs-auto').addEventListener('change', syncAutoRefresh);
  $('btn-logs-clear').addEventListener('click', async () => {
    const confirmed = await confirmDialog({
      title: 'Xoá action log?',
      message: 'Xoá toàn bộ action log của tenant hiện tại?',
      confirmLabel: 'Xoá log',
      destructive: true,
    });
    if (!confirmed) return;
    try {
      const res = await apiFetch('/logs/actions', { method: 'DELETE' });
      toast(`Đã xoá ${res.cleared} bản ghi`, 'ok');
      loadActionLogs();
    } catch (err: any) {
      toast(err.message, 'err');
    }
  });
}

export function show(_route: Route) {
  visible = true;
  scrollPending = true;
  canWrite().then((writable) => ($('btn-logs-clear').hidden = !writable));
  loadActionLogs();
  syncAutoRefresh();
}

export function hide() {
  visible = false;
  scrollPending = false;
  seq++;
  syncAutoRefresh();
}
