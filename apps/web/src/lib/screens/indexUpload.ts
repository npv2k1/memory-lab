/** Uploading from "Chỉ mục & metadata": the sheet with bank and tags, and the files in flight. */
import { $input, $, esc } from '../core/dom';
import { splitTags } from '../core/format';
import { refreshSummary } from '../core/store';
import { driveApi } from '../core/types';
import { startProcessing } from '../runs';
import { dialogButton, openDialog, type Dialog } from '../ui/dialog';
import { icon } from '../ui/icons';
import { toast } from '../ui/toast';

export type Upload = { key: number; name: string; loaded: number; total: number; error: string };

export const uploads: Upload[] = [];
let count = 0;
let sheet: Dialog | null = null;
let changed: (reload: boolean) => void = () => {};
let images = false; // the server reads images and scans
let pickable = ''; // the file picker's own list, without images

export function initUploads(onChange: (reload: boolean) => void): void {
  changed = onChange;
  const input = $input('doc-file-input');
  pickable = input.accept;
  input.addEventListener('change', () => {
    if (input.files?.length) uploadFiles(Array.from(input.files));
    input.value = '';
  });
}

export function setImageUploads(on: boolean): void {
  images = on;
  $input('doc-file-input').accept = on ? `${pickable},.png,.jpg,.jpeg,.heic,.tif,.tiff,.webp,.gif,.bmp,.avif` : pickable;
}

export function openUploadSheet(bank: string, banks: string[]): void {
  const body = document.createElement('div');
  body.className = 'idx-upload';
  body.innerHTML = `
    <button type="button" id="doc-dropzone" class="ds-upload__zone">
      ${icon('upload', { size: 24 })}
      <span class="ds-text-body-em">Kéo thả tệp vào đây, hoặc bấm để chọn</span>
      <span class="ds-text-callout ds-fg-secondary">${images ? 'PDF, DOCX, Markdown, TXT, HTML, mã nguồn và ảnh' : 'PDF, DOCX, Markdown, TXT, HTML và mã nguồn'} được lập chỉ mục ngay sau khi tải lên.</span>
    </button>
    <div class="idx-web__pair">
      <div class="ds-field">
        <label class="ds-field__label" for="upload-bank">Bank</label>
        <input id="upload-bank" class="ds-input" placeholder="default" autocomplete="off" list="upload-banks" />
        <datalist id="upload-banks">${banks.map((b) => `<option value="${esc(b)}"></option>`).join('')}</datalist>
      </div>
      <div class="ds-field">
        <label class="ds-field__label" for="upload-tags">Nhãn</label>
        <input id="upload-tags" class="ds-input" placeholder="hướng dẫn, api" autocomplete="off" />
        <span class="ds-field__helper">Cách nhau bằng dấu phẩy</span>
      </div>
    </div>`;
  const dialog = openDialog({
    id: 'upload-sheet',
    title: 'Tải tệp lên',
    body,
    footer: [dialogButton('Đóng', { onClick: () => dialog.close() })],
  });
  sheet = dialog;
  dialog.closed.then(() => {
    if (sheet === dialog) sheet = null;
  });
  body.querySelector<HTMLInputElement>('#upload-bank')!.value = bank;
  const zone = body.querySelector<HTMLElement>('#doc-dropzone')!;
  zone.focus();
  zone.addEventListener('click', () => $input('doc-file-input').click());
  zone.addEventListener('dragover', (ev) => {
    ev.preventDefault();
    zone.classList.add('is-dragover');
  });
  zone.addEventListener('dragleave', () => zone.classList.remove('is-dragover'));
  zone.addEventListener('drop', (ev) => {
    ev.preventDefault();
    if (ev.dataTransfer?.files.length) uploadFiles(Array.from(ev.dataTransfer.files));
  });
}

/** Bank and tags come from the sheet when it is open; otherwise the current space and no tags. */
export async function uploadFiles(files: File[], fallbackBank = ''): Promise<void> {
  const bank = ($('upload-bank') as HTMLInputElement | null)?.value.trim() ?? fallbackBank;
  const tags = splitTags(($('upload-tags') as HTMLInputElement | null)?.value ?? '');
  sheet?.close();
  const queued = files.map((file) => ({ file, item: { key: ++count, name: file.name, loaded: 0, total: file.size, error: '' } }));
  uploads.push(...queued.map((q) => q.item));
  changed(false);
  for (const { file, item } of queued) await uploadOne(file, item, bank, tags);
}

export function dismissUpload(key: number): void {
  const at = uploads.findIndex((u) => u.key === key);
  if (at >= 0) uploads.splice(at, 1);
  changed(false);
}

async function uploadOne(file: File, item: Upload, bank: string, tags: string[]) {
  let id = '';
  try {
    const doc = await driveApi.upload(file, {
      bank_id: bank || undefined,
      tags,
      onProgress: (loaded, total) => {
        Object.assign(item, { loaded, total });
        changed(false);
      },
    });
    id = doc.id;
    const stored = await driveApi.file(id);
    if (stored.auto_index) await startProcessing(doc.id, doc.version, doc.filename); // the server fills in /settings/features
    else toast(`Đã lưu “${doc.filename}” vào Tệp. Tệp này không được lập chỉ mục.`);
  } catch (err) {
    const message = (err as Error).message;
    toast(`${id ? 'Đã tải lên nhưng chưa xử lý được' : 'Lỗi tải lên'} “${file.name}”: ${message}`, 'err');
    if (!id) {
      item.error = message;
      changed(false);
      return;
    }
  }
  uploads.splice(uploads.indexOf(item), 1);
  refreshSummary();
  changed(true);
}
