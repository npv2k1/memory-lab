/** Pick the viewer of a preview. */
import type { DriveSettings, Preview } from '../core/types';
import { archiveViewer } from './archive';
import { blocksViewer } from './blocks';
import { noPreview } from './fallback';
import { imageViewer } from './image';
import { mediaViewer } from './media';
import { pdfViewer } from './pdf';
import { sheetViewer } from './sheet';
import { textViewer } from './text';
import type { Host, Viewer } from './types';

export function mountViewer(host: Host, preview: Preview, settings: Promise<DriveSettings>): Viewer {
  switch (preview.type) {
    case 'pdf':
      return pdfViewer(host);
    case 'text':
      return textViewer(host, preview);
    case 'image':
      return imageViewer(host, preview.converted);
    case 'video':
    case 'audio':
      return mediaViewer(host, preview.type, settings);
    case 'sheet':
      return sheetViewer(host, preview);
    case 'archive':
      return archiveViewer(host, preview);
    case 'blocks':
      return blocksViewer(host, preview);
    default:
      return noPreview(host, preview.type === 'none' ? preview.reason : '');
  }
}
