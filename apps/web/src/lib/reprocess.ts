/** "Xử lý lại với tuỳ chọn" dialog, shared by the index list and the document detail. */
import { apiFetch } from './core/api';
import { driveApi } from './core/types';
import { dialogButton, openDialog } from './ui/dialog';
import { toast } from './ui/toast';

/** Default chunk size and overlap of each unit. */
export const DEFAULT_SIZES: Record<string, [number, number]> = { tokens: [512, 64], chars: [1200, 150] };

// What the Apple parser reads, as the server judges it (READABLE_IMAGES, or a .pdf name).
const APPLE_TYPES = ['png', 'jpeg', 'heic', 'tiff', 'webp', 'gif', 'bmp', 'avif'].map((t) => `image/${t}`);
const appleReads = (f: ReprocessTarget) => APPLE_TYPES.includes(f.mime_type) || f.filename.toLowerCase().endsWith('.pdf');

export type ReprocessTarget = { filename: string; mime_type: string };

export type ProcessConfig = { parser: string; chunker: string; size_unit: string; chunk_size: number; overlap: number };

const FIELDS = `
  <div class="ds-field">
    <label class="ds-field__label" for="rp-parser">Trình đọc tài liệu</label>
    <select id="rp-parser" name="parser" class="ds-select">
      <option value="auto">Tự chọn theo loại tệp</option>
      <option value="docling">Docling (PDF, DOCX, cấu trúc bảng &amp; mục lục)</option>
      <option value="apple">Apple Vision (ảnh, PDF scan, mã QR)</option>
      <option value="text">Văn bản thuần (TXT, Markdown, mã nguồn)</option>
    </select>
  </div>
  <div class="ds-field">
    <label class="ds-field__label" for="rp-chunker">Cách chia đoạn</label>
    <select id="rp-chunker" name="chunker" class="ds-select">
      <option value="auto">Tự chọn theo loại tệp</option>
      <option value="heading">Theo tiêu đề (Markdown, HTML)</option>
      <option value="code">Theo hàm / class (mã nguồn)</option>
      <option value="fixed">Độ dài cố định theo ranh giới câu</option>
      <option value="hybrid">Theo cấu trúc tài liệu (yêu cầu Docling)</option>
    </select>
  </div>
  <div class="ds-field">
    <label class="ds-field__label" for="rp-size-unit">Đơn vị kích thước đoạn</label>
    <select id="rp-size-unit" name="size_unit" class="ds-select">
      <option value="tokens">Token</option>
      <option value="chars">Ký tự</option>
    </select>
  </div>
  <div class="ds-field">
    <label class="ds-field__label" for="rp-size">Kích thước đoạn</label>
    <input id="rp-size" name="chunk_size" class="ds-input" type="number" min="100" max="10000" required />
  </div>
  <div class="ds-field">
    <label class="ds-field__label" for="rp-overlap">Phần chồng lấp</label>
    <input id="rp-overlap" name="overlap" class="ds-input" type="number" min="0" max="9999" required />
  </div>`;

/** Starts from the current settings. null when dismissed or when they cannot be read. */
export async function askReprocessOptions(targets: ReprocessTarget[]): Promise<ProcessConfig | null> {
  let saved: any;
  let apple = false;
  try {
    const [features, drive] = await Promise.all([
      apiFetch('/settings/features'),
      driveApi.settings().catch(() => null), // only decides whether the Apple parser is offered
    ]);
    saved = features.settings;
    apple = Boolean(drive?.swift_ml);
  } catch (err) {
    toast(`Không thể đọc cài đặt xử lý: ${(err as Error).message}`, 'err');
    return null;
  }

  const form = document.createElement('form');
  form.id = 'reprocess-form';
  form.className = 'ml-dialog__form';
  form.innerHTML = FIELDS;
  const field = (name: string) => form.elements.namedItem(name) as HTMLInputElement;
  for (const name of ['parser', 'chunker', 'size_unit', 'chunk_size', 'overlap']) field(name).value = String(saved[name]);
  const option = form.querySelector<HTMLOptionElement>('option[value="apple"]')!;
  option.disabled = !apple;
  // A saved choice stays visible, with the reason it cannot run.
  if (!apple && saved.parser === 'apple') option.textContent += ' (chưa cấu hình)';
  const noHybrid = () => {
    if (field('parser').value === 'apple' && field('chunker').value === 'hybrid') field('chunker').value = 'auto';
  };
  noHybrid(); // the server refuses the pair, which older saved settings may hold
  // What is sent counts as asked for, so a default that cannot run here must not be preselected.
  if (saved.parser === 'apple' && !(apple && targets.every(appleReads))) field('parser').value = 'auto';
  field('parser').addEventListener('change', noHybrid);
  field('chunker').addEventListener('change', () => {
    if (field('chunker').value === 'hybrid') field('parser').value = 'docling';
  });
  field('size_unit').addEventListener('change', () => {
    const [size, overlap] = DEFAULT_SIZES[field('size_unit').value];
    field('chunk_size').value = String(size);
    field('overlap').value = String(overlap);
  });

  let result: ProcessConfig | null = null;
  const dialog = openDialog({
    id: 'reprocess-modal',
    title: 'Xử lý lại với tuỳ chọn',
    subtitle: `Tài liệu: ${targets.length === 1 ? targets[0].filename : `${targets.length} tệp`}`,
    body: form,
    footer: [
      dialogButton('Huỷ', { id: 'btn-cancel-reprocess', onClick: () => dialog.close() }),
      dialogButton('Bắt đầu xử lý', { variant: 'primary', type: 'submit', form: form.id }),
    ],
  });
  form.addEventListener('submit', (ev) => {
    ev.preventDefault();
    result = {
      parser: field('parser').value,
      chunker: field('chunker').value,
      size_unit: field('size_unit').value,
      chunk_size: Number(field('chunk_size').value),
      overlap: Number(field('overlap').value),
    };
    dialog.close('ok');
  });
  await dialog.closed;
  return result;
}
