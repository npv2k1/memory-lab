/// <reference types="vite/client" />
/** pdf.js with its worker, CMaps, standard fonts and image decoders served by us (no CDN). Imported lazily. */
// The legacy build carries the polyfills that older browsers need.
import * as library from 'pdfjs-dist/legacy/build/pdf.mjs';
import workerUrl from 'pdfjs-dist/legacy/build/pdf.worker.min.mjs?url';

export const pdfjs = library as unknown as typeof import('pdfjs-dist');
pdfjs.GlobalWorkerOptions.workerSrc = workerUrl;

// Vite renames assets, so pdf.js cannot build their addresses from one base URL: give it a lookup by file name.
const assets = import.meta.glob(
  ['/node_modules/pdfjs-dist/cmaps/*.bcmap', '/node_modules/pdfjs-dist/standard_fonts/*.{pfb,ttf}', '/node_modules/pdfjs-dist/wasm/{jbig2,openjpeg}.wasm'],
  { query: '?url&no-inline', import: 'default', eager: true },
) as Record<string, string>;
const byName = new Map(Object.entries(assets).map(([path, url]) => [path.slice(path.lastIndexOf('/') + 1), url]));

class BundledData {
  async fetch({ filename }: { filename: string }): Promise<Uint8Array> {
    const url = byName.get(filename);
    const response = url ? await fetch(url) : null;
    if (!response?.ok) throw new Error(`Không tải được dữ liệu của trình đọc PDF: ${filename}`);
    return new Uint8Array(await response.arrayBuffer());
  }
}

// pdf.js only asks the factory when the base URLs are set, so they are set to the names it passes on.
export const documentOptions = { BinaryDataFactory: BundledData, cMapUrl: 'cmap/', cMapPacked: true, standardFontDataUrl: 'font/', wasmUrl: 'wasm/' };
