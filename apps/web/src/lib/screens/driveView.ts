/** HTML of the Drive screen. Pure functions of API data; every string from the API goes through esc(). */
import { esc } from '../core/dom';
import { daysAgo, fileTypeMeta, formatBytes, formatDateTime, formatNumber, formatRelativeTime, toDate } from '../core/format';
import { links } from '../core/router';
import type { DriveFile, Folder, Kind, Listing, Person, SearchState, Sharing, Space } from '../core/types';
import { fileTile } from '../ui/fileTile';
import { icon } from '../ui/icons';

export const KINDS: { value: Kind; label: string; plural: string }[] = [
  { value: 'document', label: 'Tài liệu', plural: 'tài liệu' },
  { value: 'code', label: 'Mã nguồn', plural: 'mã nguồn' },
  { value: 'image', label: 'Hình ảnh', plural: 'ảnh' },
  { value: 'video', label: 'Video', plural: 'video' },
  { value: 'audio', label: 'Âm thanh', plural: 'tệp âm thanh' },
  { value: 'sheet', label: 'Bảng tính', plural: 'bảng tính' },
  { value: 'archive', label: 'Tệp nén', plural: 'tệp nén' },
  { value: 'design', label: 'Thiết kế', plural: 'thiết kế' },
  { value: 'other', label: 'Khác', plural: 'tệp khác' },
];

export const STATE_FILTERS: { value: SearchState; label: string }[] = [
  { value: 'searchable', label: 'Tìm được' },
  { value: 'processing', label: 'Đang lập chỉ mục' },
  { value: 'failed', label: 'Lỗi đọc nội dung' },
  { value: 'not_indexed', label: 'Chưa lập chỉ mục' },
  { value: 'excluded', label: 'Đã tắt nguồn' },
  { value: 'storage_only', label: 'Chỉ lưu trữ' },
];

export type SortKey = 'name' | 'owner' | 'modified' | 'size' | 'search';
export type Sort = { key: SortKey; desc: boolean };

export const SORTS: { key: SortKey; label: string; desc: boolean }[] = [
  { key: 'modified', label: 'Sửa gần đây', desc: true },
  { key: 'name', label: 'Tên', desc: false },
  { key: 'size', label: 'Kích thước', desc: true },
  { key: 'owner', label: 'Chủ sở hữu', desc: false },
  { key: 'search', label: 'Tìm kiếm', desc: false },
];

const text = new Intl.Collator('vi', { numeric: true, sensitivity: 'base' });

const COMPARE: Record<SortKey, (a: DriveFile, b: DriveFile) => number> = {
  name: (a, b) => text.compare(a.filename, b.filename),
  owner: (a, b) => text.compare(a.owner.name, b.owner.name),
  modified: (a, b) => toDate(a.modified_at).getTime() - toDate(b.modified_at).getTime(),
  size: (a, b) => a.size_bytes - b.size_bytes,
  search: (a, b) => STATE_FILTERS.findIndex((s) => s.value === a.search.state) - STATE_FILTERS.findIndex((s) => s.value === b.search.state),
};

export function sortFiles(files: DriveFile[], { key, desc }: Sort): DriveFile[] {
  return [...files].sort((a, b) => COMPARE[key](a, b) * (desc ? -1 : 1));
}

/** Same rule as the server's `q`: no case, no accents. */
export function fold(value: string): string {
  return value.normalize('NFD').replace(/[\u0300-\u036f]/g, '').replace(/đ/gi, 'd').toLowerCase();
}

export function initials(name: string): string {
  const words = name.trim().split(/\s+/);
  const letters = words.length > 1 ? words[0][0] + words[words.length - 1][0] : name.trim().slice(0, 2);
  return letters.toUpperCase();
}

const AVATAR_TONES = ['blue', 'green', 'orange', 'purple', 'pink'];

export function avatar(person: Person): string {
  const sum = [...person.principal].reduce((total, char) => total + char.charCodeAt(0), 0);
  return `<span class="ds-avatar ds-avatar--sm ds-avatar--${AVATAR_TONES[sum % AVATAR_TONES.length]}" aria-hidden="true">${esc(initials(person.name))}</span>`;
}

export function neutralAvatar(label: string): string {
  return `<span class="ds-avatar ds-avatar--sm ds-avatar--neutral" aria-hidden="true">${esc(label)}</span>`;
}

const chevron = () => icon('chevronRight', { size: 10 });

/** Space, then the folders down to the current one. `withRoot` adds "Tệp" in front. */
export function crumbsHtml(space: Space, folder: Folder | null, { withRoot = false } = {}): string {
  const items: { label: string; href: string }[] = [];
  if (withRoot) items.push({ label: 'Tệp', href: links.drive() });
  items.push({ label: space.name, href: links.drive() });
  for (const step of folder?.path ?? []) items.push({ label: step.name, href: links.folder(step.id) });
  if (folder) items.push({ label: folder.name, href: links.folder(folder.id) });
  return items
    .map((item, i) =>
      i === items.length - 1
        ? `<span class="ml-drive__crumb ds-truncate" aria-current="page" title="${esc(item.label)}">${esc(item.label)}</span>`
        : `<a class="ml-drive__crumb ds-truncate" href="${esc(item.href)}" title="${esc(item.label)}">${esc(item.label)}</a>${chevron()}`,
    )
    .join('');
}

// ---------- Folders ----------
export function folderMeta(folder: Folder): string {
  const count = `${formatNumber(folder.file_count)} tệp`;
  if (folder.shared_with) return `${count} · chia sẻ với ${formatNumber(folder.shared_with)} người`;
  const kinds = KINDS.filter((kind) => folder.kinds[kind.value]);
  if (!folder.index_enabled) return `${count} · đã tắt nguồn`;
  if (!kinds.length || kinds.some((kind) => kind.value === 'document' || kind.value === 'code')) return count;
  if (kinds.length === 1) return `${formatNumber(folder.file_count)} ${kinds[0].plural}`;
  return `${count} · ${kinds.map((kind) => kind.plural).join(', ')}`;
}

export function foldersHtml(folders: Folder[]): string {
  const cards = folders
    .map(
      (folder) => `<li class="ml-group ml-drive__folder" data-folder="${esc(folder.id)}">
        <a class="ml-row" href="${esc(links.folder(folder.id))}" data-fk="folder:${esc(folder.id)}" title="${esc(folder.name)}">
          ${icon('folderFill', { size: 28, className: folder.index_enabled ? 'ml-drive__folder-icon' : 'ml-drive__folder-icon is-off' })}
          <span class="ml-drive__stack">
            <span class="ds-text-body-em ds-truncate">${esc(folder.name)}</span>
            <span class="ds-text-callout ds-fg-secondary ds-truncate">${esc(folderMeta(folder))}</span>
          </span>
        </a>
        <button type="button" class="ds-btn ds-btn--ghost ds-btn--icon ds-btn--sm ml-drive__more" data-folder-more data-fk="folder-more:${esc(folder.id)}" aria-haspopup="menu" aria-label="Thao tác với thư mục ${esc(folder.name)}">${icon('dots', { size: 14 })}</button>
      </li>`,
    )
    .join('');
  return `<section class="ml-drive__section" aria-labelledby="drive-folders-label">
    <h2 class="ml-section-label" id="drive-folders-label">Thư mục</h2>
    <ul class="ml-drive__folders">${cards}</ul>
  </section>`;
}

// ---------- Search state ----------
const badge = (tone: string, label: string, title = '') =>
  `<span class="ds-badge ds-badge--${tone} ds-badge--pill"${title ? ` title="${esc(title)}"` : ''}>${esc(label)}</span>`;

export function stateLabel(file: DriveFile): string {
  const { state, chunk_count, progress, error } = file.search;
  if (state === 'searchable') return badge('green', `Tìm được · ${formatNumber(chunk_count)} đoạn`);
  if (state === 'failed') return badge('red', 'Lỗi đọc nội dung', error ?? '');
  if (state === 'storage_only') return badge('neutral', 'Chỉ lưu trữ');
  if (state === 'not_indexed') return badge('neutral', 'Chưa lập chỉ mục');
  if (state === 'excluded') return badge('neutral', 'Đã tắt nguồn', 'Tệp vẫn xem được nhưng không xuất hiện trong tìm kiếm và Tri thức');
  const percent = progress > 0 ? ` · ${Math.round(progress)}%` : '';
  return `<span class="ml-drive__busy"><span class="ds-spinner ds-spinner--sm" aria-hidden="true"></span><span class="ds-text-callout ds-fg-secondary">Đang lập chỉ mục${percent}</span></span>`;
}

// ---------- Table ----------
function headCell(key: SortKey, label: string, sort: Sort, className: string): string {
  const active = sort.key === key;
  const direction = active ? (sort.desc ? 'descending' : 'ascending') : 'none';
  return `<th scope="col" class="${className}" aria-sort="${direction}">
    <button type="button" class="ml-drive__sort" data-sort="${key}" data-fk="sort:${key}">${esc(label)}${active ? `<span aria-hidden="true">${sort.desc ? ' ↓' : ' ↑'}</span>` : ''}</button>
  </th>`;
}

const moreButton = (file: DriveFile) =>
  `<button type="button" class="ds-btn ds-btn--ghost ds-btn--icon ds-btn--sm ml-drive__more" data-file-more data-fk="more:${esc(file.id)}" aria-haspopup="menu" aria-label="Thao tác với ${esc(file.filename)}">${icon('dots', { size: 14 })}</button>`;

/** Folders a file is in, for results that come from more than one folder. */
const place = (file: DriveFile) => file.path.map((step) => step.name).join(' / ');

export function tableHtml(files: DriveFile[], sort: Sort, showPlace: boolean): string {
  const rows = files
    .map((file) => {
      const where = showPlace && file.path.length ? `<span class="ds-text-callout ds-fg-secondary ds-truncate" title="${esc(place(file))}">${esc(place(file))}</span>` : '';
      return `<tr data-file="${esc(file.id)}">
        <th scope="row" class="ml-drive__c-name">
          <a class="ml-drive__name" href="${esc(links.preview(file.id))}" title="${esc(file.filename)}" data-fk="file:${esc(file.id)}">
            ${fileTile(file.extension)}
            <span class="ml-drive__stack"><span class="ds-text-body-em ds-truncate">${esc(file.filename)}</span>${where}<span class="ml-drive__sub">${stateLabel(file)}</span></span>
          </a>
        </th>
        <td class="ml-drive__c-owner"><span class="ds-truncate" title="${esc(file.owner.name)}">${esc(file.owner.name)}</span></td>
        <td class="ml-drive__c-date ds-fg-secondary" title="${esc(formatDateTime(file.modified_at))}">${esc(formatRelativeTime(file.modified_at))}</td>
        <td class="ml-drive__c-size ds-fg-secondary">${esc(formatBytes(file.size_bytes))}</td>
        <td class="ml-drive__c-state">${stateLabel(file)}</td>
        <td class="ml-drive__c-more">${moreButton(file)}</td>
      </tr>`;
    })
    .join('');
  return `<div class="ml-group ml-drive__tablewrap"><table class="ml-drive__table">
    <thead><tr>
      ${headCell('name', 'Tên', sort, 'ml-drive__c-name')}
      ${headCell('owner', 'Chủ sở hữu', sort, 'ml-drive__c-owner')}
      ${headCell('modified', 'Sửa lần cuối', sort, 'ml-drive__c-date')}
      ${headCell('size', 'Kích thước', sort, 'ml-drive__c-size')}
      ${headCell('search', 'Tìm kiếm', sort, 'ml-drive__c-state')}
      <th scope="col" class="ml-drive__c-more"><span class="ds-sr-only">Thao tác</span></th>
    </tr></thead>
    <tbody>${rows}</tbody>
  </table></div>`;
}

// ---------- Grid and thumbnails ----------
const line = (style = '') => `<span class="ml-thumb__line"${style ? ` style="${style}"` : ''}></span>`;
const page = `<div class="ml-thumb__page"><span class="ml-thumb__line ml-thumb__line--title"></span>${line()}${line()}${line('width:80%')}${line()}${line('width:65%')}</div>`;

/** Drawn by kind, not rendered from the content. */
const ART: Record<Kind, string> = {
  document: page,
  other: page,
  code: `<div class="ml-thumb__page ml-art-code">${line()}${line()}${line()}${line()}${line()}</div>`,
  sheet: `<div class="ml-thumb__page ml-art-sheet">${line().repeat(12)}</div>`,
  image: '<div class="ml-art ml-art-flow"><span></span><i></i><span></span><i></i><b></b></div>',
  design: '<div class="ml-art ml-art-flow"><span></span><i></i><span></span><i></i><b></b></div>',
  video: `<div class="ml-art ml-art-video"><span>${icon('play', { size: 16 })}</span></div>`,
  audio: `<div class="ml-art ml-art-audio">${'<span></span>'.repeat(9)}</div>`,
  archive: '<div class="ml-art ml-art-zip"><span><i></i></span></div>',
};

/** Bitmaps the browser draws itself (not SVG), small enough to be fetched whole for a thumbnail. */
const BITMAPS = ['png', 'jpg', 'jpeg', 'webp', 'gif', 'avif', 'bmp'];
const THUMB_MAX_BYTES = 8 * 1024 * 1024;

export function thumbHtml(file: DriveFile): string {
  const picture = BITMAPS.includes(file.extension.toLowerCase()) && file.size_bytes <= THUMB_MAX_BYTES;
  const source = picture ? ` data-thumb="${esc(file.id)}" data-version="${esc(file.version)}"` : '';
  return `<div class="ml-thumb"${source}><span class="ds-badge ds-badge--neutral ml-thumb__badge">${esc(fileTypeMeta(file.extension).label)}</span>${ART[file.kind] ?? page}</div>`;
}

function gridMeta(file: DriveFile): string {
  const { state } = file.search;
  if (state === 'searchable') {
    const modified = toDate(file.modified_at);
    const when = daysAgo(modified) <= 0 ? 'hôm nay' : formatRelativeTime(modified).toLowerCase();
    return `${file.owner.name} · ${when} · tìm được`;
  }
  const label = STATE_FILTERS.find((item) => item.value === state)!.label.toLowerCase();
  return `${file.owner.name} · ${formatBytes(file.size_bytes)} · ${label}`;
}

export function gridHtml(files: DriveFile[]): string {
  return `<ul class="ml-drive__grid">${files
    .map(
      (file) => `<li class="ml-drive__tile" data-file="${esc(file.id)}">
        <a href="${esc(links.preview(file.id))}" data-fk="file:${esc(file.id)}" title="${esc(file.filename)}">
          ${thumbHtml(file)}
          <span class="ds-text-body-em ds-truncate">${esc(file.filename)}</span>
          <span class="ds-text-callout ds-fg-secondary ds-truncate">${esc(gridMeta(file))}</span>
        </a>
        ${moreButton(file)}
      </li>`,
    )
    .join('')}</ul>`;
}

// ---------- Info panel ----------
const ACCESS_LABELS = { edit: 'Có thể sửa', view: 'Chỉ xem', none: 'Không có quyền' };

function accessRows(sharing: Sharing, spaceName: string): string {
  const row = (mark: string, name: string, access: string) =>
    `<div class="ml-drive__who">${mark}<span class="ds-text-body ds-truncate" title="${esc(name)}">${esc(name)}</span><span class="ds-text-callout ds-fg-secondary">${esc(access)}</span></div>`;
  const rows = [];
  if (sharing.owner) rows.push(row(avatar(sharing.owner), sharing.owner.name, 'Chủ sở hữu'));
  for (const person of sharing.people) {
    if (person.principal === sharing.owner?.principal) continue;
    rows.push(row(avatar(person), person.name, ACCESS_LABELS[person.access]));
  }
  rows.push(row(neutralAvatar(initials(spaceName)), `Cả không gian ${spaceName}`, ACCESS_LABELS[sharing.effective.everyone]));
  return rows.join('');
}

/** `sharing`: null while loading, a string when it could not be loaded. */
export function panelHtml(file: DriveFile, space: Space, sharing: Sharing | string | null): string {
  const tags = file.tags.length ? file.tags.join(', ') : 'Chưa có';
  const who =
    sharing === null
      ? '<span class="ds-skeleton ds-skeleton--text" aria-label="Đang tải"></span>'
      : typeof sharing === 'string'
        ? `<p class="ds-text-callout ds-fg-secondary" role="alert">Không tải được danh sách quyền: ${esc(sharing)}</p>`
        : accessRows(sharing, space.name);
  const rows: [string, string][] = [
    ['Chủ sở hữu', esc(file.owner.name)],
    ['Không gian', `${esc(space.name)} (bank ${esc(file.bank_id)})`],
    ['Sửa lần cuối', esc(formatRelativeTime(file.modified_at))],
    ['Phiên bản', `${formatNumber(file.version_count)} · <a href="${esc(links.preview(file.id))}">Xem lịch sử</a>`],
    ['Nhãn', esc(tags)],
    ['Tìm kiếm', file.search.state === 'searchable' ? badge('green', `${formatNumber(file.search.chunk_count)} đoạn đã lập chỉ mục`) : stateLabel(file)],
  ];
  return `<button type="button" class="ds-dialog__close ml-drive__panel-close" data-panel-close data-fk="panel-close" aria-label="Đóng thông tin tệp">${icon('close', { size: 12 })}</button>
    ${thumbHtml(file)}
    <div class="ml-drive__stack">
      <h2 class="ds-text-title-2-em ml-drive__panel-name">${esc(file.filename)}</h2>
      <span class="ds-text-callout ds-fg-secondary">${esc(fileTypeMeta(file.extension).label)} · ${esc(formatBytes(file.size_bytes))}</span>
    </div>
    <div class="ml-drive__panel-actions" data-file="${esc(file.id)}">
      <a class="ds-btn ds-btn--primary ds-btn--sm" href="${esc(links.preview(file.id))}" data-fk="panel-preview">Xem trước</a>
      <button type="button" class="ds-btn ds-btn--secondary ds-btn--sm" data-panel-share data-fk="panel-share">Chia sẻ</button>
      <button type="button" class="ds-btn ds-btn--secondary ds-btn--icon ds-btn--sm" data-file-more data-fk="panel-more" aria-haspopup="menu" aria-label="Thêm thao tác">${icon('dots', { size: 14 })}</button>
    </div>
    <dl class="ml-drive__facts ds-text-body">${rows.map(([term, value]) => `<dt class="ds-fg-secondary">${term}</dt><dd>${value}</dd>`).join('')}</dl>
    <div class="ml-drive__stack ml-drive__access">
      <h3 class="ml-section-label">Ai có quyền</h3>
      ${who}
    </div>`;
}

// ---------- Usage ----------
export const NEAR_QUOTA = 0.9;

export function usageHtml(usage: Listing['usage']): string {
  const { bytes, limit_bytes: limit, trash_bytes: trash, backend } = usage;
  const where = backend === 's3' ? 'lưu trên S3' : 'lưu trên máy chủ';
  if (!limit) return `<div class="ml-drive__usage"><span class="ds-text-callout ds-fg-secondary">Đã dùng ${esc(formatBytes(bytes))} · ${where}</span></div>`;
  const percent = Math.min(100, Math.round((bytes / limit) * 100));
  const bar = `<span class="ds-progress" role="progressbar" aria-label="Dung lượng Drive đã dùng" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${percent}"><span class="ds-progress__bar" style="display:block;--progress-value:${percent}%"></span></span>`;
  if (bytes / limit < NEAR_QUOTA) {
    return `<div class="ml-drive__usage">${bar}<span class="ds-text-callout ds-fg-secondary">Đã dùng ${esc(formatBytes(bytes))} trên hạn mức ${esc(formatBytes(limit))} · ${where}</span></div>`;
  }
  return `<div class="ml-group ml-drive__quota">
    <div class="ds-alert ds-alert--warning" role="status">
      ${icon('warning', { size: 18, className: 'ds-alert__icon' })}
      <div class="ds-alert__body">
        <div class="ds-alert__title">Drive đã dùng ${percent}% hạn mức</div>
        <p class="ds-alert__desc">Còn ${esc(formatBytes(Math.max(0, limit - bytes)))}. Khi đầy, tải lên mới sẽ bị dừng; tệp đã có vẫn xem và tìm được.</p>
      </div>
    </div>
    <div class="ml-drive__quota-numbers">
      <span class="ds-text-body-em">${esc(formatBytes(bytes))} trên ${esc(formatBytes(limit))} · ${where}</span>
      <span class="ds-text-callout ds-fg-secondary">Thùng rác đang giữ ${esc(formatBytes(trash))}</span>
    </div>
    <div class="ml-drive__quota-bar">${bar}</div>
    <div class="ml-drive__quota-actions">
      <button type="button" class="ds-btn ds-btn--secondary ds-btn--sm" data-empty-trash data-fk="empty-trash"${trash ? '' : ' disabled'}>Dọn thùng rác</button>
      <button type="button" class="ds-btn ds-btn--secondary ds-btn--sm" data-largest data-fk="largest">Xem tệp lớn nhất</button>
    </div>
  </div>`;
}

// ---------- Empty and loading ----------
export function emptyFolderHtml(name: string, space: Space, indexed: boolean, canEdit: boolean): string {
  const reading = indexed ? ` Tài liệu sẽ được đọc vào kho tri thức của không gian ${space.name}.` : '';
  const hint = canEdit ? `Kéo thả tệp hoặc thư mục vào đây. Nhận mọi loại tệp.${reading}` : 'Bạn chỉ có quyền xem nên không tải tệp lên được.';
  return `<div class="ds-upload__zone ml-drive__empty">
    <span class="ml-drive__empty-icon">${icon('upload', { size: 24 })}</span>
    <span class="ds-text-title-3-em ml-drive__empty-title">“${esc(name)}” chưa có tệp nào</span>
    <span class="ds-text-callout ds-fg-secondary">${esc(hint)}</span>
    <div class="ml-drive__empty-actions">
      ${canEdit ? '<button type="button" class="ds-btn ds-btn--primary ds-btn--sm" data-empty-upload data-fk="empty-upload">Tải lên</button>' : ''}
      <button type="button" class="ds-btn ds-btn--secondary ds-btn--sm" data-empty-share data-fk="empty-share">${name === space.name ? 'Chia sẻ không gian' : 'Chia sẻ thư mục'}</button>
    </div>
  </div>`;
}

export function skeletonHtml(): string {
  const card = (title: number, meta: number) =>
    `<div><span class="ds-skeleton ds-skeleton--rect"></span><span class="ds-skeleton ds-skeleton--text" style="width:${title}%"></span><span class="ds-skeleton ds-skeleton--text" style="width:${meta}%"></span></div>`;
  return `<div class="ml-group ml-drive__skeleton" role="status" aria-busy="true" aria-label="Đang tải">${card(80, 50)}${card(70, 40)}${card(85, 55)}</div>`;
}
