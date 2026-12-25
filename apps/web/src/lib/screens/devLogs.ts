import { apiFetch } from '../core/api';
import { $, $input, $select, esc } from '../core/dom';
import type { Route } from '../core/router';
import { confirmDialog } from '../ui/dialog';
import { toast } from '../ui/toast';

let visible = false;
let timer: number | undefined;
let logsCache: any[] = [];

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
  try {
    logsCache = await apiFetch(`/logs/actions?${params}`);
    $('logs-meta').textContent = `${logsCache.length} bản ghi · ${logsCache.filter((e) => e.status === 'error').length} lỗi`;
    if (!logsCache.length) {
      tbody.innerHTML = `<tr><td colspan="7" style="color:var(--ink-muted);">Chưa có action nào khớp bộ lọc.</td></tr>`;
      return;
    }
    tbody.innerHTML = logsCache
      .map((e, i) => {
        const time = new Date(e.ts).toLocaleTimeString('vi-VN', { hour12: false }) + '.' + String(new Date(e.ts).getMilliseconds()).padStart(3, '0');
        return `
          <tr class="${e.status === 'error' ? 'log-row-error' : ''}">
            <td style="font-family:var(--font-mono);font-size:12px;white-space:nowrap;" title="${esc(e.ts)}">${esc(time)}</td>
            <td><span class="tag-pill log-kind-${esc(e.kind)}">${esc(e.kind)}</span></td>
            <td style="font-family:var(--font-mono);font-size:12.5px;">${esc(e.action)}</td>
            <td><span class="log-status ${e.status === 'error' ? 'is-err' : 'is-ok'}">${esc(e.status)}</span></td>
            <td style="text-align:right;font-family:var(--font-mono);font-size:12px;">${e.duration_ms ?? ''}</td>
            <td>${e.request_id ? `<button type="button" class="btn btn-ghost btn-sm log-rid" data-log-rid="${esc(e.request_id)}">${esc(e.request_id)}</button>` : ''}</td>
            <td style="font-size:12.5px;color:var(--ink-secondary);">
              ${e.error ? `<div style="color:var(--danger);">${esc(e.error)}</div>` : ''}
              <div>${esc(logSummary(e))}</div>
              <button type="button" class="btn btn-ghost btn-sm" style="padding:2px 0;" data-log-detail="${i}">JSON</button>
              <pre class="code-box" data-log-pre="${i}" hidden></pre>
            </td>
          </tr>`;
      })
      .join('');
  } catch (err: any) {
    tbody.innerHTML = `<tr><td colspan="7" style="color:var(--danger);">${esc(err.message)}</td></tr>`;
  }
}

function syncAutoRefresh() {
  window.clearInterval(timer);
  if (visible && $input('logs-auto').checked) timer = window.setInterval(loadActionLogs, 3000);
}

export function init() {
  $('logs-tbody').addEventListener('click', (ev) => {
    const target = ev.target as HTMLElement;
    const rid = target.closest<HTMLElement>('[data-log-rid]')?.dataset.logRid;
    if (rid) {
      $input('logs-request-id').value = rid;
      loadActionLogs();
      return;
    }
    const idx = target.closest<HTMLElement>('[data-log-detail]')?.dataset.logDetail;
    if (idx === undefined) return;
    const pre = document.querySelector<HTMLElement>(`[data-log-pre="${idx}"]`);
    if (!pre) return;
    pre.hidden = !pre.hidden;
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
  loadActionLogs();
  syncAutoRefresh();
}

export function hide() {
  visible = false;
  syncAutoRefresh();
}
