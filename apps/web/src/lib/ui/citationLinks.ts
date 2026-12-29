import { sourceHref } from '../core/api';
import { esc } from '../core/dom';

/** PDF, text and bitmap images open in the browser; the server only lets HTML and other files be downloaded. */
export function isViewable(mime: string): boolean {
  return mime === 'application/pdf' || (mime.startsWith('text/') && mime !== 'text/html') || /^image\/(png|jpeg|gif|webp|bmp|avif)$/.test(mime);
}

/** Links to read the original: the PDF at its page, the text file, or the web page it came from. */
export function citationLinks(chunk: any, page: number | null | undefined): string {
  const links: string[] = [];
  if (isViewable(chunk.mime_type || '')) {
    const atPage = chunk.mime_type === 'application/pdf' && page != null;
    const href = esc(sourceHref(chunk.document_id, chunk.version) + (atPage ? `#page=${page}` : ''));
    links.push(`<a class="btn btn-sm" href="${href}" target="_blank" rel="noopener" data-source-link>${atPage ? `Mở trang ${page}` : 'Mở tệp gốc'}</a>`);
  }
  if (chunk.source_uri) {
    links.push(`<a class="btn btn-sm" href="${esc(chunk.source_uri)}" target="_blank" rel="noopener noreferrer">Mở trang web</a>`);
  }
  return links.join('');
}
