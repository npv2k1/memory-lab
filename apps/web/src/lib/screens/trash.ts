import { apiFetch } from '../core/api';
import { $, esc } from '../core/dom';
import { formatBytes, formatDate } from '../core/format';
import type { Route } from '../core/router';
import { refreshSummary } from '../core/store';
import { driveApi } from '../core/types';
import { confirmDialog } from '../ui/dialog';
import { toast } from '../ui/toast';

async function loadTrash() {
  const wrap = $('trash-list');
  try {
    renderTrash(wrap, await driveApi.trashed());
  } catch (err: any) {
    wrap.innerHTML = `<div class="card empty-state"><div class="empty-title">Không thể tải thùng rác</div><p class="empty-sub">${esc(err.message)}</p></div>`;
  }
}

function renderTrash(wrap: HTMLElement, docs: Awaited<ReturnType<typeof driveApi.trashed>>) {
  if (!docs.length) {
    wrap.innerHTML = `<div class="card empty-state"><div class="empty-title">Thùng rác trống</div></div>`;
    return;
  }
  wrap.innerHTML = docs
    .map((d) => {
      const data = `data-doc-ver="${esc(d.version)}" data-doc-name="${esc(d.filename)}"`;
      const purge = d.purge_after ? ` · Xoá hẳn vào ${esc(formatDate(d.purge_after))}` : '';
      return `
        <div class="doc-row">
          <div class="doc-main" style="cursor:default;">
            <div class="doc-name-line">
              <span class="doc-ext">${esc(d.extension || 'txt')}</span>
              <span class="doc-filename">${esc(d.filename)}</span>
            </div>
            <div class="doc-meta-line">${esc(formatBytes(d.size_bytes))}${purge}</div>
          </div>
          <div style="display:flex;gap:8px;">
            <button type="button" class="btn btn-sm" data-trash-restore="${esc(d.id)}" ${data}>Khôi phục</button>
            <button type="button" class="btn btn-ghost btn-sm" data-trash-purge="${esc(d.id)}" ${data}>Xoá hẳn</button>
          </div>
        </div>
      `;
    })
    .join('');

  const act = async (btn: HTMLButtonElement, path: string, method: string, done: string) => {
    btn.disabled = true;
    try {
      await apiFetch(path, { method });
      toast(`${done} “${btn.dataset.docName}”`, 'ok');
      refreshSummary();
      await loadTrash();
    } catch (err: any) {
      btn.disabled = false;
      toast(`Không thực hiện được: ${err.message}`, 'err');
    }
  };
  wrap.querySelectorAll<HTMLButtonElement>('[data-trash-restore]').forEach((btn) => {
    btn.addEventListener('click', () =>
      act(btn, `/documents/${encodeURIComponent(btn.dataset.trashRestore!)}/restore?version=${btn.dataset.docVer}`, 'POST', 'Đã khôi phục'));
  });
  wrap.querySelectorAll<HTMLButtonElement>('[data-trash-purge]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const confirmed = await confirmDialog({
        title: 'Xoá hẳn?',
        message: `Xoá hẳn “${btn.dataset.docName}”? Không khôi phục lại được.`,
        confirmLabel: 'Xoá hẳn',
        destructive: true,
      });
      if (confirmed) act(btn, `/documents/${encodeURIComponent(btn.dataset.trashPurge!)}?purge=true&version=${btn.dataset.docVer}`, 'DELETE', 'Đã xoá hẳn');
    });
  });
}

export function init() {}

export function show(_route: Route) {
  loadTrash();
}

export function hide() {}
