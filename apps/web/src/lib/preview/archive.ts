/** Contents of an archive as a tree, and unpacking it into the Drive. */
import { apiFetch, jsonBody } from '../core/api';
import { esc } from '../core/dom';
import { formatBytes, formatNumber } from '../core/format';
import { links, navigate } from '../core/router';
import { refreshSummary } from '../core/store';
import { driveApi, type ExtractResult } from '../core/types';
import { dialogButton, openDialog } from '../ui/dialog';
import { icon } from '../ui/icons';
import { toast } from '../ui/toast';
import { download } from './fallback';
import type { Host, PreviewOf, Viewer } from './types';

type Node = { name: string; dir: boolean; size: number; files: number; children: Map<string, Node> };

const node = (name: string, dir: boolean): Node => ({ name, dir, size: 0, files: 0, children: new Map() });

/** Folders that the archive does not list are made from the paths of their files. */
function tree(entries: PreviewOf<'archive'>['entries']): Node {
  const root = node('', true);
  for (const entry of entries) {
    const parts = entry.path.split('/').filter(Boolean);
    let at = root;
    parts.forEach((part, i) => {
      const dir = entry.dir || i < parts.length - 1;
      const key = `${dir ? 'd' : 'f'}/${part}`;
      if (!at.children.has(key)) at.children.set(key, node(part, dir));
      if (!entry.dir) at.files++;
      at = at.children.get(key)!;
    });
    if (!entry.dir) at.size = entry.size;
  }
  return root;
}

function rows(parent: Node, depth: number, open: boolean): string {
  const sorted = [...parent.children.values()].sort((a, b) => Number(b.dir) - Number(a.dir) || a.name.localeCompare(b.name, 'vi'));
  return sorted
    .map((child) => {
      const pad = `style="padding-inline-start:${16 + depth * 24}px"`;
      if (!child.dir) {
        return `<li><div class="ml-row fp-entry" ${pad}><span class="fp-entry__icon"></span><span class="ds-text-body ds-truncate" title="${esc(child.name)}">${esc(child.name)}</span><span class="ds-text-callout ds-fg-secondary">${esc(formatBytes(child.size))}</span></div></li>`;
      }
      return `<li><button type="button" class="ml-row fp-entry" aria-expanded="${open}" ${pad}>
          <span class="fp-entry__icon">${icon('folderFill')}</span><span class="ds-text-body ds-truncate" title="${esc(child.name)}">${esc(child.name)}/</span>
          <span class="ds-text-callout ds-fg-secondary">${formatNumber(child.files)} tệp</span></button>
        <ul ${open ? '' : 'hidden'}>${rows(child, depth + 1, open)}</ul></li>`;
    })
    .join('');
}

/** Index the readable files that came out, one by one, without a notice for each. */
async function indexExtracted(ids: string[]): Promise<void> {
  let started = 0;
  let failed = 0;
  for (const id of ids) {
    try {
      const file = await driveApi.file(id);
      if (!file.auto_index || file.search.state !== 'not_indexed') continue;
      await apiFetch(`/documents/${encodeURIComponent(id)}/versions/${encodeURIComponent(file.version)}/process?background=true`, jsonBody('POST', {}));
      started++;
    } catch {
      failed++;
    }
  }
  if (failed) toast(`${failed} tệp chưa đưa vào chỉ mục được. Mở từng tệp để thử lại.`, 'err');
  else if (started) toast(`Đang đưa ${started} tệp vào chỉ mục…`);
  refreshSummary();
}

function report(result: ExtractResult) {
  if (!result.skipped.length) {
    toast(`Đã giải nén ${result.files} tệp vào “${result.folder.name}”`, 'ok', {
      action: { label: 'Mở thư mục', onClick: () => navigate(links.folder(result.folder.id)) },
    });
    return;
  }
  const list = result.skipped.map((s) => `<li><strong>${esc(s.name)}</strong>: ${esc(s.reason)}</li>`).join('');
  const dialog = openDialog({
    title: `Đã giải nén ${result.files} tệp, bỏ qua ${result.skipped.length}`,
    subtitle: `Thư mục “${result.folder.name}”`,
    body: `<ul class="fp-skipped ds-text-callout">${list}</ul>`,
    footer: [
      dialogButton('Đóng', { onClick: () => dialog.close() }),
      dialogButton('Mở thư mục', {
        variant: 'primary',
        onClick: () => {
          dialog.close();
          navigate(links.folder(result.folder.id));
        },
      }),
    ],
  });
}

export function archiveViewer(host: Host, preview: PreviewOf<'archive'>): Viewer {
  host.meta(['Tệp nén', `${formatNumber(preview.file_count)} tệp`, `${formatBytes(preview.total_size)} sau giải nén`]);
  const reason = !preview.extractable
    ? 'Không giải nén được tại đây: chỉ hỗ trợ tệp zip không đặt mật khẩu.'
    : host.version !== host.file.version
      ? 'Chỉ giải nén được phiên bản mới nhất.'
      : '';
  const canEdit = host.file.my_access === 'edit';
  host.stage.innerHTML = `<div class="fp-center fp-center--fill"><div class="ml-group fp-archive">
    <div class="fp-scroll fp-archive__list" tabindex="0" role="region" aria-label="Danh sách tệp trong tệp nén">
      ${preview.entries.length ? `<ul>${rows(tree(preview.entries), 0, preview.entries.length <= 200)}</ul>` : '<p class="fp-note">Tệp nén trống.</p>'}
    </div>
    ${preview.truncated ? '<p class="fp-note" role="status">Danh sách đã được cắt bớt.</p>' : ''}
    ${canEdit && reason ? `<p class="fp-note" id="fp-extract-why">${esc(reason)}</p>` : ''}
    <div class="fp-archive__foot">
      ${canEdit ? `<button type="button" class="ds-btn ds-btn--primary ds-btn--sm" data-extract ${reason ? 'disabled aria-describedby="fp-extract-why"' : ''}>Giải nén vào Drive</button>` : ''}
      <button type="button" class="ds-btn ds-btn--secondary ds-btn--sm" data-download>Tải xuống</button>
    </div>
  </div></div>`;

  host.stage.querySelector('.fp-archive__list')!.addEventListener('click', (ev) => {
    const button = (ev.target as Element).closest('button[aria-expanded]');
    if (!button) return;
    const open = button.getAttribute('aria-expanded') !== 'true';
    button.setAttribute('aria-expanded', String(open));
    (button.nextElementSibling as HTMLElement).hidden = !open;
  });
  host.stage.querySelector('[data-download]')!.addEventListener('click', () => download(host));
  host.stage.querySelector<HTMLButtonElement>('[data-extract]')?.addEventListener('click', async (ev) => {
    const button = ev.currentTarget as HTMLButtonElement;
    button.disabled = true;
    button.textContent = 'Đang giải nén…';
    try {
      const result = (await driveApi.extract(host.file.id)) as ExtractResult & { file_ids?: string[] };
      report(result);
      indexExtracted(result.file_ids ?? []);
    } catch (err) {
      toast(`Không giải nén được: ${(err as Error).message}`, 'err');
    }
    button.disabled = false;
    button.textContent = 'Giải nén vào Drive';
  });
  return {};
}
