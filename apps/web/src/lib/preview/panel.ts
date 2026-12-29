/** The side panel: facts about the file, its chunks and its history. */
import { esc } from '../core/dom';
import { formatBytes, formatDateTime, formatNumber, formatRelativeTime } from '../core/format';
import { links } from '../core/router';
import { driveApi, type Activity, type Citation, type DriveFileDetail, type FileVersion } from '../core/types';
import { createSegmented } from '../ui/segmented';
import { errorState, skeleton } from '../ui/states';
import type { Chunk, DocDetail } from './types';

export type Tab = 'info' | 'chunks' | 'activity';

export type PanelData = {
  file: DriveFileDetail;
  version: string; // the one being viewed
  spaceName: string;
  comparable: boolean; // versions can be diffed
  detail: DocDetail | Error | null; // null: still loading
  selected: number | null; // chunk index
  insights: HTMLElement; // draws and updates itself; the panel only places it
  images: boolean; // swift-ml is configured
  photo: HTMLElement | null; // images only; draws and updates itself too
};

// No browser preview, so there is nothing to draw boxes on. HEIC has one while swift-ml is configured.
const hasImagePreview = (extension: string, images: boolean) =>
  !['tif', 'tiff', ...(images ? [] : ['heic', 'heif'])].includes(extension.toLowerCase());

export type PanelActions = {
  selectChunk: (index: number) => void;
  compare: (version: FileVersion) => void;
  download: (version: FileVersion) => void;
  editTags: () => void;
  process: () => void;
  retry: () => void;
};

const VERBS: Record<Activity['action'], string> = {
  uploaded: 'đã tải lên',
  versioned: 'đã tải phiên bản mới',
  renamed: 'đã đổi tên',
  moved: 'đã di chuyển',
  tagged: 'đã sửa nhãn',
  shared: 'đã thay đổi chia sẻ',
  indexed: 'đã đưa vào chỉ mục',
  index_failed: 'lập chỉ mục thất bại',
  trashed: 'đã chuyển vào thùng rác',
  restored: 'đã khôi phục',
  transcribed: 'đã chép lời',
};

export function createPanel(aside: HTMLElement, actions: PanelActions, initial: Tab) {
  let data: PanelData | null = null;
  let tab: Tab = initial;
  let dead = false;
  // Loaded once per refresh of the file, when their tab is first opened.
  let activity: Activity[] | Error | null = null;
  let citations: Citation[] | Error | null = null;
  let asked = { activity: false, citations: false };

  aside.innerHTML = `<div class="fp-tabs"></div><div class="fp-panel"></div><div class="fp-ask"></div>`;
  const body = aside.querySelector<HTMLElement>('.fp-panel')!;
  const ask = aside.querySelector<HTMLElement>('.fp-ask')!;
  const segmented = createSegmented<Tab>({
    label: 'Ngăn thông tin',
    options: [
      { value: 'info', label: 'Thông tin' },
      { value: 'chunks', label: 'Đoạn' },
      { value: 'activity', label: 'Hoạt động' },
    ],
    value: tab,
    onChange: (value) => {
      tab = value;
      draw();
    },
  });
  aside.querySelector('.fp-tabs')!.append(segmented.el);
  const chunkTab = segmented.el.querySelector<HTMLElement>('[data-value="chunks"]')!;

  const storageOnly = () => data!.file.search.state === 'storage_only';
  const detail = () => (data!.detail && !(data!.detail instanceof Error) ? data!.detail : null);

  // ---------- Thông tin ----------
  function searchState(): string {
    const { file } = data!;
    const { search } = file;
    const canEdit = file.my_access === 'edit';
    const retry = data!.images || file.kind !== 'image'; // no reader for images while swift-ml is off
    const button = (label: string) =>
      canEdit ? ` <button type="button" class="ds-btn ds-btn--secondary ds-btn--sm" data-process>${label}</button>` : '';
    switch (search.state) {
      case 'searchable':
        return `<span class="ds-badge ds-badge--green ds-badge--pill">Tìm được</span>`;
      case 'processing':
        return `<span class="ds-badge ds-badge--blue ds-badge--pill">Đang xử lý ${Math.round(search.progress)}%</span>`;
      case 'failed':
        return `<span class="ds-badge ds-badge--red ds-badge--pill">Lỗi</span>${retry ? button('Thử lại') : ''}
          ${search.error ? `<span class="ds-text-callout fp-danger">${esc(search.error)}</span>` : ''}`;
      case 'not_indexed':
        return `<span class="ds-badge ds-badge--neutral ds-badge--pill">Chưa vào chỉ mục</span>${button('Đưa vào chỉ mục')}`;
      case 'excluded':
        return `<span class="ds-badge ds-badge--neutral ds-badge--pill">Đã tắt tìm kiếm</span>
          <span class="ds-text-callout ds-fg-secondary">Thư mục hoặc không gian không đưa tệp vào Tri thức.</span>`;
      default:
        return `<span class="ds-badge ds-badge--neutral ds-badge--pill">Chỉ lưu trữ</span>
          <span class="ds-text-callout ds-fg-secondary">Xem và tải về được, không tìm theo nội dung.</span>`;
    }
  }

  function facts(): string {
    const { file, spaceName } = data!;
    // Office MIME types are a line long and say less than the extension.
    const type = file.mime_type.includes('/vnd.') ? file.extension.toUpperCase() : file.mime_type || 'không rõ kiểu';
    const folders = file.path.map((p) => ` › <a href="${esc(links.folder(p.id))}">${esc(p.name)}</a>`).join('');
    const space = spaceName === file.bank_id ? spaceName : `${spaceName} (bank ${file.bank_id})`;
    const tags = file.tags.length ? esc(file.tags.join(', ')) : '<span class="ds-fg-secondary">Chưa có</span>';
    const edit = file.my_access === 'edit' ? ' <button type="button" class="ds-btn ds-btn--ghost ds-btn--sm" data-tags aria-label="Sửa nhãn">Sửa</button>' : '';
    const web = file.source_uri && /^https?:/i.test(file.source_uri) ? file.source_uri : '';
    const rows: [string, string][] = [
      ['Chủ sở hữu', esc(file.owner.name)],
      ['Không gian', esc(space)],
      ['Vị trí', `<a href="${esc(links.drive())}">Tệp</a>${folders}`],
      ['Kích thước', `${esc(formatBytes(file.size_bytes))} · <span title="${esc(file.mime_type)}">${esc(type)}</span>`],
      ['Tìm kiếm', `<div class="fp-state">${searchState()}</div>`],
      ...(web ? ([['Nguồn', `<a href="${esc(web)}" target="_blank" rel="noopener noreferrer">${esc(web)}</a>`]] as [string, string][]) : []),
      ['Sửa lần cuối', `<span title="${esc(formatDateTime(file.modified_at))}">${esc(formatRelativeTime(file.modified_at))}</span> · ${esc(file.modified_by.name)}`],
      ['Nhãn', tags + edit],
    ];
    return `<dl class="ds-text-body fp-facts">${rows.map(([k, v]) => `<dt class="ds-fg-secondary">${k}</dt><dd>${v}</dd>`).join('')}</dl>`;
  }

  function versions(): string {
    const { file, version, comparable } = data!;
    const rows = file.versions.map((v) => {
      const viewed = v.version === version;
      const label = `Phiên bản ${v.number}${v.current ? ' · hiện tại' : ''}`;
      const name = viewed
        ? `<span class="ds-text-body" aria-current="true">${label}</span>`
        : `<a class="ds-text-body ds-fg-secondary" href="${esc(links.preview(file.id, { v: v.current ? undefined : v.version }))}">${label}</a>`;
      return `<div class="ml-row fp-version" data-version="${esc(v.version)}">
        <span class="fp-version__name">${name}
          <span class="ds-text-callout ds-fg-secondary" title="${esc(formatDateTime(v.created_at))}">${esc(formatRelativeTime(v.created_at))} · ${esc(v.created_by.name)} · ${esc(formatBytes(v.size_bytes))}</span></span>
        ${comparable && !viewed ? `<button type="button" class="ds-btn ds-btn--ghost ds-btn--sm" data-compare aria-label="So sánh với phiên bản ${v.number}">So sánh</button>` : ''}
        <button type="button" class="ds-btn ds-btn--ghost ds-btn--sm" data-get aria-label="Tải phiên bản ${v.number}">Tải</button>
      </div>`;
    });
    return `<div class="fp-section"><h3 class="ml-section-label">Phiên bản</h3>
      <div class="ml-group fp-flat">${rows.join('')}</div>
      ${storageOnly() ? '' : '<span class="ds-text-callout ds-fg-secondary">Tìm kiếm chỉ trả về phiên bản mới nhất.</span>'}</div>`;
  }

  function info(): string {
    const entities = detail()?.top_entities ?? [];
    const chips = entities
      .map((e) => `<a class="ds-chip" href="${esc(links.explore('do-thi', e.id))}">${esc(e.name)}</a>`)
      .join('');
    const indexed =
      data!.file.search.chunk_count && !storageOnly()
        ? `<a class="ds-text-callout" href="${esc(links.doc(data!.file.id, { v: data!.version }))}">Xem trong Chỉ mục &amp; metadata</a>`
        : '';
    return `${facts()}${indexed}<div data-photo></div><div data-insights></div>
      ${chips ? `<div class="fp-section"><h3 class="ml-section-label">Thực thể trong tệp</h3><div class="ds-cluster fp-chips">${chips}</div></div>` : ''}
      ${versions()}`;
  }

  // ---------- Đoạn ----------
  function where(chunk: Chunk): string {
    if (chunk.page != null) return `trang ${chunk.page}`;
    return chunk.line_start != null ? `dòng ${chunk.line_start}` : '';
  }

  function rowBody(chunk: Chunk, on: boolean): string {
    // In code, a "#" comment looks like a Markdown heading to the server: the symbol names the chunk better.
    // Elsewhere the last step of the heading path is enough.
    const name = chunk.element_type === 'code' ? (chunk.symbol ?? '') : (chunk.heading.split(' › ').pop() ?? '');
    const title = name || `Đoạn ${chunk.index + 1}`;
    const suffix = on && name ? ` · Đoạn ${chunk.index + 1}` : '';
    let text = chunk.text.replace(/^\s{0,3}#{1,6}\s+/gm, chunk.element_type === 'code' ? '$&' : '').trimStart();
    if (name && text.startsWith(name)) text = text.slice(name.length).trimStart(); // the title is already above
    const chips = on && chunk.entities.length ? `<span class="ds-cluster fp-chips">${chunk.entities.map((e) => `<span class="ds-chip">${esc(e.name)}</span>`).join('')}</span>` : '';
    return `<span class="fp-chunk__head"><span class="ds-text-callout-em ${on ? 'ds-fg-key' : 'ds-fg-secondary'} ds-truncate" title="${esc(title)}">${esc(title)}${suffix}</span>
        <span class="ds-text-subhead ds-fg-secondary">${where(chunk)}</span></span>
      <span class="ds-text-body ds-line-clamp-2">${esc(text.slice(0, 240))}</span>${chips}`;
  }

  function usedAsSource(): string {
    if (citations instanceof Error) return `<p class="ds-text-callout fp-danger" role="alert">Không tải được nơi đã trích dẫn: ${esc(citations.message)}</p>`;
    if (!citations?.length) return '';
    // One entry for each query, listing every chunk it returned.
    const byQuery = new Map<string, number[]>();
    for (const c of citations) byQuery.set(c.query, [...(byQuery.get(c.query) ?? []), c.chunk_index + 1]);
    const items = [...byQuery].slice(0, 3).map(([query, found]) => {
      const chunks = [...new Set(found)].sort((a, b) => a - b).join(', ');
      return `<span class="ds-text-callout ds-fg-secondary">Đoạn ${chunks} xuất hiện trong kết quả cho “${esc(query)}”.</span>
        <a class="ds-text-callout-em" href="${esc(links.ask({ q: query, bank: data!.file.bank_id }))}">Mở tìm kiếm này</a>`;
    });
    return `<div class="fp-cited"><span class="ds-text-callout-em">Được dùng làm nguồn</span>${items.join('')}</div>`;
  }

  function chunksTab(): string {
    if (data!.detail === null) return skeleton(4);
    if (data!.detail instanceof Error) return errorState('Không tải được các đoạn', data!.detail, { retry: true });
    const { file, selected } = data!;
    const { chunks } = data!.detail;
    if (!chunks.length) {
      const retry = file.search.state === 'failed' && (data!.images || file.kind !== 'image');
      const process = file.my_access === 'edit' && (file.search.state === 'not_indexed' || retry);
      const why =
        file.search.state === 'processing'
          ? 'Tệp đang được xử lý. Các đoạn sẽ hiện ở đây khi xong.'
          : file.search.state === 'failed'
            ? `Xử lý thất bại: ${file.search.error || 'lỗi không xác định'}`
            : 'Tệp chưa được đưa vào chỉ mục nên chưa có đoạn nào.';
      return `<p class="ds-text-callout ds-fg-secondary fp-text-p">${esc(why)}</p>
        ${process ? '<button type="button" class="ds-btn ds-btn--primary ds-btn--sm" data-process>Đưa vào chỉ mục</button>' : ''}`;
    }
    const rows = chunks.map(
      (c) => `<button type="button" class="ml-row fp-chunk" data-chunk="${c.index}" aria-current="${c.index === selected}">${rowBody(c, c.index === selected)}</button>`,
    );
    return `<p class="ds-text-callout ds-fg-secondary fp-text-p">Tệp này đã qua Chỉ mục: ${formatNumber(chunks.length)} đoạn, ${formatNumber(file.search.entity_count)} thực thể.${file.kind !== 'image' ? ` Bấm một đoạn để tô nó ${file.extension === 'pdf' ? 'trên trang' : 'trong tệp'}.` : chunks.some((c) => c.boxes?.length) && hasImagePreview(file.extension, data!.images) ? ' Bấm một đoạn để khoanh nó trên ảnh.' : ''}</p>
      <div class="ml-group fp-flat">${rows.join('')}</div>${usedAsSource()}`;
  }

  // ---------- Hoạt động ----------
  function activityTab(): string {
    if (activity === null) return skeleton(4);
    if (activity instanceof Error) return errorState('Không tải được hoạt động', activity, { retry: true });
    if (!activity.length) return '<p class="ds-text-callout ds-fg-secondary">Chưa có hoạt động nào.</p>';
    return `<ol class="fp-activity">${activity
      .map(
        (a) => `<li><span class="ds-text-body"><strong>${esc(a.actor.name)}</strong> ${VERBS[a.action] ?? esc(a.action)}</span>
          ${a.detail ? `<span class="ds-text-callout ds-fg-secondary">${esc(a.detail)}</span>` : ''}
          <span class="ds-text-subhead ds-fg-secondary" title="${esc(formatDateTime(a.at))}">${esc(formatRelativeTime(a.at))}</span></li>`,
      )
      .join('')}</ol>`;
  }

  // ---------- Common ----------
  async function load(kind: 'activity' | 'citations') {
    if (asked[kind]) return;
    asked[kind] = true;
    const id = data!.file.id;
    const result = await (kind === 'activity' ? driveApi.activity(id) : driveApi.citations(id)).catch((err: Error) => err);
    if (dead || data!.file.id !== id) return;
    if (kind === 'activity') activity = result as Activity[] | Error;
    else citations = result as Citation[] | Error;
    if (tab === (kind === 'activity' ? 'activity' : 'chunks')) draw();
  }

  function askButton(): string {
    const { file } = data!;
    if (file.search.state === 'storage_only') return '';
    if (file.search.state !== 'searchable') {
      return '<button type="button" class="ds-btn ds-btn--secondary" disabled title="Tệp chưa tìm được theo nội dung">Hỏi về tệp này</button>';
    }
    return `<a class="ds-btn ds-btn--secondary" href="${esc(links.ask({ tep: file.id, phamVi: 'tep', bank: file.bank_id }))}">Hỏi về tệp này</a>`;
  }

  function draw() {
    if (!data) return;
    chunkTab.hidden = storageOnly();
    if (storageOnly() && tab === 'chunks') tab = 'info';
    segmented.set(tab);
    const count = detail()?.chunks.length;
    chunkTab.textContent = count === undefined ? 'Đoạn' : `Đoạn · ${formatNumber(count)}`;
    // Keep the scroll position when the same tab is painted again.
    const at = body.dataset.tab === tab ? body.scrollTop : 0;
    const listed = body.querySelector('[data-chunk]');
    body.innerHTML = tab === 'info' ? info() : tab === 'chunks' ? chunksTab() : activityTab();
    body.dataset.tab = tab;
    body.querySelector('[data-insights]')?.replaceWith(data.insights);
    if (data.photo) body.querySelector('[data-photo]')?.replaceWith(data.photo);
    body.scrollTop = at;
    // A list that appears with a chunk already chosen (?doan=) starts at that chunk. Only the panel scrolls.
    const chosen = listed ? null : body.querySelector('[data-chunk][aria-current="true"]');
    if (chosen) body.scrollTop += chosen.getBoundingClientRect().top - body.getBoundingClientRect().top - body.clientHeight / 3;
    ask.innerHTML = askButton();
    if (tab === 'activity') load('activity');
    if (tab === 'chunks' && detail()?.chunks.length) load('citations');
  }

  body.addEventListener('click', (ev) => {
    const target = ev.target as Element;
    const version = () => data!.file.versions.find((v) => v.version === target.closest<HTMLElement>('[data-version]')!.dataset.version)!;
    const chunk = target.closest<HTMLElement>('[data-chunk]');
    if (chunk) actions.selectChunk(Number(chunk.dataset.chunk));
    else if (target.closest('[data-compare]')) actions.compare(version());
    else if (target.closest('[data-get]')) actions.download(version());
    else if (target.closest('[data-tags]')) actions.editTags();
    else if (target.closest('[data-process]')) actions.process();
    else if (target.closest('[data-retry]')) {
      if (tab === 'activity') {
        activity = null;
        asked.activity = false;
        draw();
      } else actions.retry();
    }
  });

  return {
    get tab() {
      return tab;
    },
    render(next: PanelData) {
      if (data?.file !== next.file) {
        activity = citations = null;
        asked = { activity: false, citations: false };
      }
      data = next;
      draw();
    },
    /** Move the highlight without repainting the list, so keyboard focus stays on the row. */
    select(index: number | null) {
      if (!data) return;
      data.selected = index;
      const chunks = detail()?.chunks;
      if (tab !== 'chunks' || !chunks) return;
      body.querySelectorAll<HTMLElement>('[data-chunk]').forEach((row) => {
        const on = Number(row.dataset.chunk) === index;
        if (row.getAttribute('aria-current') === String(on)) return;
        row.setAttribute('aria-current', String(on));
        const chunk = chunks.find((c) => c.index === Number(row.dataset.chunk))!;
        row.innerHTML = rowBody(chunk, on);
        if (on) row.scrollIntoView({ block: 'nearest' });
      });
    },
    open(next: Tab) {
      tab = next;
      draw();
    },
    destroy() {
      dead = true;
      aside.replaceChildren();
    },
  };
}
