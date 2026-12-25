/** "Chỉ mục & metadata": upload, web sources and the list of documents. */
import { apiFetch, jsonBody, sourceHref, uploadFile } from '../core/api';
import { $, $input, $select, esc } from '../core/dom';
import { formatBytes, formatRelativeTime, splitTags } from '../core/format';
import { links, type Route } from '../core/router';
import { refreshSummary } from '../core/store';
import type { DocumentRecord, UploadedDocument } from '../core/types';
import { askReprocessOptions } from '../reprocess';
import { onRunChange, startProcessing, trackRun, type RunChange } from '../runs';
import { confirmDialog } from '../ui/dialog';
import { toast } from '../ui/toast';

const STAGE_ORDER = [
  { key: 'parse', label: 'Đọc' },
  { key: 'normalize', label: 'Chuẩn hoá' },
  { key: 'chunk', label: 'Chia đoạn' },
  { key: 'enrich', label: 'Trích thực thể' },
  { key: 'index', label: 'Lập chỉ mục' },
];

let visible = false;
let docsCache: any[] = [];
let docsSource = '';
let sourcesTimer: number | undefined;

async function loadWebSources() {
  window.clearTimeout(sourcesTimer);
  try {
    const sources: any[] = await apiFetch('/sources');
    renderWebSources(sources);
    const busy = sources.some((s) => s.status === 'queued' || s.status === 'crawling');
    if (busy && visible) {
      sourcesTimer = window.setTimeout(async () => {
        await loadDocuments(); // pages appear one by one while the crawl runs
        await loadWebSources();
        refreshSummary();
      }, 3000);
    }
  } catch (err: any) {
    $('web-sources').hidden = false;
    $('web-sources-list').innerHTML = `<p class="empty-sub">Không thể tải nguồn web: ${esc(err.message)}</p>`;
  }
}

const SOURCE_STATUS: Record<string, [string, string]> = {
  queued: ['status-pending', 'Đang chờ'],
  crawling: ['status-processing', '⟳ Đang tải'],
  ready: ['status-ready', '✓ Đã nạp'],
  failed: ['status-error', '⚠ Lỗi'],
};

function renderWebSources(sources: any[]) {
  $('web-sources').hidden = !sources.length;
  const wrap = $('web-sources-list');
  wrap.innerHTML = sources
    .map((s) => {
      const [cls, label] = SOURCE_STATUS[s.status] || SOURCE_STATUS.queued;
      const meta = [
        `${s.page_count} trang`,
        s.last_crawled_at && `Cập nhật ${formatRelativeTime(s.last_crawled_at)}`,
        s.refresh_interval_hours && `Tự cập nhật mỗi ${s.refresh_interval_hours} giờ`,
        s.bank_id !== 'default' && `Bank ${s.bank_id}`,
        ...s.tags.map((t: string) => `#${t}`),
      ].filter(Boolean);
      return `
        <div class="doc-row">
          <div>
            <div class="doc-name-line">
              <span class="doc-ext">web</span>
              <a class="doc-filename" href="${esc(s.root_url)}" target="_blank" rel="noopener noreferrer">${esc(s.root_url)}</a>
            </div>
            <div class="doc-meta-line">${esc(meta.join(' · '))}</div>
            ${s.error ? `<div style="font-size:12px;color:var(--danger);margin-top:4px;">Lý do: ${esc(s.error)}</div>` : ''}
          </div>
          <span class="status-pill ${cls}">${label}</span>
          <div class="doc-menu-wrap">
            <button type="button" class="btn btn-ghost btn-icon" data-source-menu aria-label="Thao tác nguồn web">⋯</button>
            <div class="doc-menu" hidden>
              <button type="button" data-source-refresh="${esc(s.id)}">Cập nhật ngay</button>
              <button type="button" data-source-delete="${esc(s.id)}">Xoá nguồn, giữ tài liệu</button>
              <button type="button" class="is-danger" data-source-delete="${esc(s.id)}" data-with-documents>Xoá nguồn và tài liệu</button>
            </div>
          </div>
        </div>
      `;
    })
    .join('');

  wrap.querySelectorAll<HTMLButtonElement>('[data-source-menu]').forEach((btn) => {
    btn.addEventListener('click', (ev) => {
      ev.stopPropagation();
      const menu = btn.nextElementSibling as HTMLElement;
      const open = menu.hidden;
      closeAllDocMenus();
      menu.hidden = !open;
    });
  });

  wrap.querySelectorAll<HTMLButtonElement>('[data-source-refresh]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      closeAllDocMenus();
      try {
        await apiFetch(`/sources/${btn.dataset.sourceRefresh}/refresh`, { method: 'POST' });
        toast('Đang cập nhật nguồn web…');
        await loadWebSources();
      } catch (err: any) {
        toast(`Không thể cập nhật: ${err.message}`, 'err');
      }
    });
  });

  wrap.querySelectorAll<HTMLButtonElement>('[data-source-delete]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      closeAllDocMenus();
      const withDocuments = 'withDocuments' in btn.dataset;
      const confirmed = await confirmDialog({
        title: 'Xoá nguồn web?',
        message: withDocuments
          ? 'Xoá nguồn web này cùng mọi tài liệu đã nạp từ nó?'
          : 'Xoá nguồn web này? Tài liệu đã nạp vẫn được giữ.',
        confirmLabel: withDocuments ? 'Xoá nguồn và tài liệu' : 'Xoá nguồn',
        destructive: true,
      });
      if (!confirmed) return;
      try {
        await apiFetch(`/sources/${btn.dataset.sourceDelete}?delete_documents=${withDocuments}`, { method: 'DELETE' });
        toast('Đã xoá nguồn web', 'ok');
        refreshSummary();
        await Promise.all([loadWebSources(), loadDocuments()]);
      } catch (err: any) {
        toast(`Không thể xoá: ${err.message}`, 'err');
      }
    });
  });
}

async function addWebSource() {
  const value = (id: string) => $input(id).value.trim();
  try {
    await apiFetch(
      '/sources/web',
      jsonBody('POST', {
        url: value('web-url'),
        max_depth: Number($select('web-depth').value),
        max_pages: Number(value('web-max-pages')),
        refresh_interval_hours: $select('web-interval').value ? Number($select('web-interval').value) : null,
        bank_id: value('web-bank') || null,
        tags: splitTags(value('web-tags')),
      }),
    );
    $input('web-url').value = '';
    toggleWebForm(false);
    toast('Đang nạp trang web trong nền…');
    await loadWebSources();
  } catch (err: any) {
    toast(`Không thể nạp trang: ${err.message}`, 'err');
  }
}

function toggleWebForm(open: boolean) {
  $('web-source-form').hidden = !open;
  $('btn-toggle-web-form').setAttribute('aria-expanded', String(open));
  if (open) $('web-url').focus();
}

async function loadDocuments() {
  try {
    docsCache = await apiFetch<DocumentRecord[]>('/documents');
    renderDocumentsList();
    // Auto-watch any currently processing runs
    for (const d of docsCache) {
      if (d.latest_run?.status === 'processing' && d.latest_run.pipeline_run_id) {
        trackRun(d.latest_run.pipeline_run_id, d.id, d.version);
      }
    }
  } catch (err: any) {
    $('docs-list').innerHTML = `<div class="card empty-state"><div class="empty-title">Không thể tải danh sách tài liệu</div><p class="empty-sub">${esc(err.message)}</p></div>`;
  }
}

function renderStatusHtml(run: any): string {
  if (!run) return `<span class="status-pill status-pending">Chưa xử lý</span>`;
  if (run.status === 'completed') return `<span class="status-pill status-ready">✓ Sẵn sàng</span>`;
  if (run.status === 'processing') {
    const pct = Number(run.progress || 10);
    return `<span class="status-pill status-processing">⟳ Đang xử lý · ${pct}%</span>`;
  }
  if (run.status === 'failed') {
    const reason = run.error_message || run.error_type || 'Lỗi xử lý';
    return `<span class="status-pill status-error" title="${esc(reason)}">⚠ Lỗi</span>`;
  }
  return `<span class="status-pill status-pending">Cần xử lý lại</span>`;
}

function renderFiveStepBar(run: any): string {
  const stages = run.stages || {};
  const pct = Number(run.progress || 10);
  return `
    <div class="doc-progress-wrap" data-progress-run="${esc(run.pipeline_run_id)}">
      <div style="display:flex;justify-content:space-between;font-size:12px;color:var(--ink-secondary);">
        <span>Đang xử lý tài liệu…</span>
        <strong>${pct}%</strong>
      </div>
      <div class="steps-5">
        ${STAGE_ORDER.map((s) => {
          const st = stages[s.key] || 'pending';
          const cls = st === 'completed' ? 'is-done' : st === 'running' ? 'is-running' : '';
          return `
            <div class="step-item ${cls}">
              <div class="step-bar"></div>
              <span class="step-label">${s.label}</span>
            </div>
          `;
        }).join('')}
      </div>
    </div>
  `;
}

function renderDocumentsList() {
  const wrap = $('docs-list');
  $('known-banks').innerHTML = Array.from(new Set(docsCache.map((d) => d.bank_id))).map((b) => `<option value="${esc(b)}"></option>`).join('');
  $('docs-source-filter').hidden = !docsCache.some((d) => d.source === 'web');
  if ($('docs-source-filter').hidden) docsSource = '';
  document.querySelectorAll<HTMLElement>('[data-docs-source]').forEach((chip) => {
    chip.classList.toggle('is-active', chip.dataset.docsSource === docsSource);
  });
  const shown = docsCache.filter((d) => !docsSource || (d.source === 'web') === (docsSource === 'web'));
  if (!docsCache.length) {
    wrap.innerHTML = `
      <div class="card empty-state">
        <div class="empty-title">Chưa có tài liệu nào</div>
        <p class="empty-sub">Kéo thả tệp PDF, DOCX, Markdown hoặc TXT vào khung phía trên để bắt đầu xây dựng kho tri thức.</p>
      </div>
    `;
    return;
  }

  if (!shown.length) {
    wrap.innerHTML = `<div class="card empty-state"><div class="empty-title">Chưa có tài liệu tải lên</div></div>`;
    return;
  }

  wrap.innerHTML = shown
    .map((d) => {
      const run = d.latest_run;
      const labels = [d.bank_id !== 'default' && `Bank ${d.bank_id}`, ...(d.tags || []).map((t: string) => `#${t}`)].filter(Boolean);
      const chunksLabel = run?.chunk_count ? `${run.chunk_count} đoạn` : formatBytes(d.size_bytes);
      const updated = formatRelativeTime(run?.updated_at || d.updated_ts);
      const errDetail =
        run?.status === 'failed' && run.error_message
          ? `<div style="font-size:12px;color:var(--danger);margin-top:4px;">Lý do: ${esc(run.error_message)}</div>`
          : '';
      const progressBar = run?.status === 'processing' ? renderFiveStepBar(run) : '';
      const key = `${esc(d.id)}:${esc(d.version)}`;
      const data = `data-doc-ver="${esc(d.version)}" data-doc-name="${esc(d.filename)}"`;

      return `
        <div class="doc-row" data-doc-row="${key}">
          <a class="doc-main" href="${esc(links.doc(d.id, { v: d.version }))}">
            <div class="doc-name-line">
              <span class="doc-ext">${esc(d.extension || 'txt')}</span>
              <span class="doc-filename">${esc(d.filename)}</span>
            </div>
            <div class="doc-meta-line">${esc(chunksLabel)} ${updated ? '· Cập nhật ' + esc(updated) : ''}${labels.length ? ' · ' + esc(labels.join(' · ')) : ''}</div>
            ${errDetail}
          </a>

          <div data-status-slot="${key}">${renderStatusHtml(run)}</div>

          <div class="doc-menu-wrap">
            <button type="button" class="btn btn-ghost btn-icon" data-toggle-menu="${key}" aria-label="Thao tác">⋯</button>
            <div class="doc-menu" data-menu-panel="${key}" hidden>
              <button type="button" data-doc-reprocess="${esc(d.id)}" ${data}>Xử lý lại</button>
              <button type="button" data-doc-reprocess-opts="${esc(d.id)}" ${data}>Xử lý lại với tuỳ chọn…</button>
              ${d.source_uri ? `<a href="${esc(d.source_uri)}" target="_blank" rel="noopener noreferrer">Mở trang web</a>` : ''}
              <a href="${esc(sourceHref(d.id, d.version, true))}" download="${esc(d.filename)}" data-source-link>Tải xuống</a>
              <button type="button" class="is-danger" data-doc-delete="${esc(d.id)}" data-doc-name="${esc(d.filename)}">Xoá tài liệu</button>
            </div>
          </div>

          ${progressBar}
        </div>
      `;
    })
    .join('');

  wrap.querySelectorAll<HTMLButtonElement>('[data-toggle-menu]').forEach((btn) => {
    btn.addEventListener('click', (ev) => {
      ev.stopPropagation();
      const key = btn.dataset.toggleMenu!;
      wrap.querySelectorAll<HTMLElement>('.doc-menu').forEach((m) => {
        if (m.dataset.menuPanel !== key) m.hidden = true;
      });
      const target = wrap.querySelector<HTMLElement>(`.doc-menu[data-menu-panel="${CSS.escape(key)}"]`);
      if (target) target.hidden = !target.hidden;
    });
  });

  wrap.querySelectorAll<HTMLButtonElement>('[data-doc-reprocess]').forEach((btn) => {
    btn.addEventListener('click', () => {
      closeAllDocMenus();
      startProcessing(btn.dataset.docReprocess!, btn.dataset.docVer!, btn.dataset.docName!);
    });
  });

  wrap.querySelectorAll<HTMLButtonElement>('[data-doc-reprocess-opts]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      closeAllDocMenus();
      const { docReprocessOpts, docVer, docName } = btn.dataset;
      const config = await askReprocessOptions(docName!);
      if (config) startProcessing(docReprocessOpts!, docVer!, docName!, config);
    });
  });

  wrap.querySelectorAll<HTMLButtonElement>('[data-doc-delete]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      closeAllDocMenus();
      const { docDelete, docName: name } = btn.dataset;
      const confirmed = await confirmDialog({
        title: 'Chuyển vào thùng rác?',
        message: `Chuyển tài liệu “${name}” vào thùng rác?`,
        confirmLabel: 'Chuyển vào thùng rác',
        destructive: true,
      });
      if (!confirmed) return;
      try {
        await apiFetch(`/documents/${encodeURIComponent(docDelete!)}`, { method: 'DELETE' });
        toast(`Đã chuyển “${name}” vào thùng rác`, 'ok');
        refreshSummary();
        await loadDocuments();
      } catch (err: any) {
        toast(`Không thể xoá: ${err.message}`, 'err');
      }
    });
  });
}

function closeAllDocMenus() {
  document.querySelectorAll<HTMLElement>('.doc-menu').forEach((m) => (m.hidden = true));
}

async function uploadAndAutoProcessFiles(files: FileList | File[]) {
  for (const file of Array.from(files)) {
    try {
      const params = new URLSearchParams(splitTags($input('upload-tags').value).map((t) => ['tags', t]));
      const bank = $input('upload-bank').value.trim();
      if (bank) params.set('bank_id', bank);
      toast(`Đang tải lên “${file.name}”…`);
      const doc = await uploadFile<UploadedDocument>(`/documents?${params}`, file);
      await loadDocuments();
      await startProcessing(doc.id, doc.version, doc.filename); // server fills in /settings/features
      refreshSummary();
    } catch (err: any) {
      toast(`Lỗi tải lên “${file.name}”: ${err.message}`, 'err');
    }
  }
}

function onRun({ docId, version, manifest, finished }: RunChange) {
  if (finished) {
    if (visible) loadDocuments();
    return;
  }
  const doc = docsCache.find((d) => d.id === docId && d.version === version);
  if (!doc || !manifest) return;
  doc.latest_run = { ...doc.latest_run, ...manifest, chunk_count: manifest.chunk_count ?? doc.latest_run?.chunk_count ?? 0 };
  if (visible) renderDocumentsList();
}

export function init() {
  onRunChange(onRun);

  const dropzone = $('doc-dropzone');
  const fileInput = $input('doc-file-input');

  $('btn-pick-files').addEventListener('click', () => fileInput.click());
  document.querySelectorAll<HTMLElement>('[data-docs-source]').forEach((chip) => {
    chip.addEventListener('click', () => {
      docsSource = chip.dataset.docsSource!;
      renderDocumentsList();
    });
  });
  $('btn-toggle-web-form').addEventListener('click', () => toggleWebForm($('web-source-form').hidden));
  $('web-source-form').addEventListener('submit', (ev) => {
    ev.preventDefault();
    addWebSource();
  });
  dropzone.addEventListener('click', (ev) => {
    if (ev.target !== fileInput) fileInput.click();
  });
  dropzone.addEventListener('keydown', (ev) => {
    if (ev.key === 'Enter' || ev.key === ' ') {
      ev.preventDefault();
      fileInput.click();
    }
  });
  dropzone.addEventListener('dragover', (ev) => {
    ev.preventDefault();
    dropzone.classList.add('is-dragover');
  });
  dropzone.addEventListener('dragleave', () => dropzone.classList.remove('is-dragover'));
  dropzone.addEventListener('drop', (ev) => {
    ev.preventDefault();
    dropzone.classList.remove('is-dragover');
    if (ev.dataTransfer?.files?.length) uploadAndAutoProcessFiles(ev.dataTransfer.files);
  });
  fileInput.addEventListener('change', () => {
    if (fileInput.files?.length) {
      uploadAndAutoProcessFiles(Array.from(fileInput.files));
      fileInput.value = '';
    }
  });

  document.addEventListener('click', closeAllDocMenus);
  window.addEventListener('keydown', (ev) => {
    if (ev.key === 'Escape') closeAllDocMenus();
  });
}

export function show(_route: Route) {
  visible = true;
  loadDocuments();
  loadWebSources();
}

export function hide() {
  visible = false;
  window.clearTimeout(sourcesTimer);
  closeAllDocMenus();
}
