/** The panel shown instead of a preview, and getting at the original file. */
import { apiBlob, blobUrl, openSource, sourceHref } from '../core/api';
import { esc } from '../core/dom';
import { fileTypeMeta, formatBytes, formatRelativeTime } from '../core/format';
import { links } from '../core/router';
import { copyLink } from '../screens/driveActions';
import { toast } from '../ui/toast';
import type { Host, Viewer } from './types';

export function download(host: Pick<Host, 'file' | 'version'>): void {
  openSource(host.file.id, host.version, { download: true, filename: host.file.filename }).catch((err) =>
    toast(`Không tải được tệp: ${err.message}`, 'err'),
  );
}

/** The JPEG the server makes of a picture no browser shows (HEIC). */
export function convertedSource(host: Pick<Host, 'file' | 'version'>): { url: Promise<string>; release: () => void } {
  let released = false;
  let object = '';
  const path = `/drive/files/${encodeURIComponent(host.file.id)}/derived/preview?version=${encodeURIComponent(host.version)}`;
  const url = apiBlob(path).then((blob) => {
    object = URL.createObjectURL(blob);
    if (released) URL.revokeObjectURL(object);
    return object;
  });
  return {
    url,
    release() {
      released = true;
      if (object) URL.revokeObjectURL(object);
    },
  };
}

/**
 * Address of the original for <img> and <video>. With a key set, the file is fetched first;
 * release() frees that copy.
 */
export function mediaSource(host: Pick<Host, 'file' | 'version'>): { url: Promise<string>; release: () => void } {
  let released = false;
  let object = '';
  const url = blobUrl(host.file.id, host.version).then((value) => {
    if (value !== sourceHref(host.file.id, host.version)) object = value;
    if (released && object) URL.revokeObjectURL(object);
    return value;
  });
  return {
    url,
    release() {
      released = true;
      if (object) URL.revokeObjectURL(object);
    },
  };
}

export function noPreview(host: Host, reason: string): Viewer {
  const { file } = host;
  const { label, tone } = fileTypeMeta(file.extension);
  const tile = `<span class="ml-filetile fp-none__tile ml-tone-${tone}" aria-hidden="true">${esc(label)}</span>`;
  const generic = 'Không có bản xem trước cho loại tệp này';
  const detail = !reason || reason === generic ? 'Tệp vẫn được lưu nguyên vẹn, có phiên bản và chia sẻ như mọi tệp khác.' : reason;
  host.stage.innerHTML = `<div class="fp-scroll fp-center"><div class="ml-group fp-none">
    ${tile}
    <h2 class="ds-text-title-3-em fp-none__title">${generic}</h2>
    <p class="ds-text-callout ds-fg-secondary fp-none__text">${esc(detail)}</p>
    <dl class="ds-text-callout fp-none__meta">
      <dt class="ds-fg-secondary">Kiểu</dt><dd>${esc(file.mime_type || 'không rõ')}</dd>
      <dt class="ds-fg-secondary">Kích thước</dt><dd>${esc(formatBytes(file.size_bytes))}</dd>
      <dt class="ds-fg-secondary">Tải lên</dt><dd>${esc(file.owner.name)} · ${esc(formatRelativeTime(file.created_at))}</dd>
    </dl>
    <div class="ds-cluster fp-none__actions">
      <button type="button" class="ds-btn ds-btn--primary ds-btn--sm" data-download>Tải xuống</button>
      <button type="button" class="ds-btn ds-btn--secondary ds-btn--sm" data-copy-link>Sao chép liên kết</button>
    </div>
  </div></div>`;
  host.stage.querySelector('[data-download]')!.addEventListener('click', () => download(host));
  host.stage.querySelector('[data-copy-link]')!.addEventListener('click', () => copyLink(links.preview(file.id)));
  return {};
}
