/** Changes to the open file: the "more" menu of the preview screen. */
import { apiFetch } from '../core/api';
import { splitTags } from '../core/format';
import { links, navigate } from '../core/router';
import { refreshSummary } from '../core/store';
import { driveApi, type DriveFileDetail } from '../core/types';
import { askReprocessOptions } from '../reprocess';
import { startProcessing } from '../runs';
import { confirmDialog, dialogButton, openDialog, promptDialog } from '../ui/dialog';
import { toast } from '../ui/toast';

const fail = (what: string, err: unknown) => toast(`${what}: ${(err as Error).message}`, 'err');

export async function rename(file: DriveFileDetail, changed: () => void): Promise<void> {
  const filename = await promptDialog({ title: 'Đổi tên tệp', label: 'Tên tệp', value: file.filename });
  if (!filename || filename === file.filename) return;
  try {
    await driveApi.updateFile(file.id, { filename });
    changed();
  } catch (err) {
    fail('Không đổi được tên', err);
  }
}

/** Its own dialog: promptDialog does not allow an empty value, which here removes every tag. */
export async function editTags(file: DriveFileDetail, changed: () => void): Promise<void> {
  const form = document.createElement('form');
  form.id = 'fp-tags-form';
  form.className = 'ds-field';
  form.innerHTML = `<label class="ds-field__label" for="fp-tags-input">Nhãn, cách nhau bằng dấu phẩy</label>
    <input id="fp-tags-input" class="ds-input" autocomplete="off" autofocus />`;
  const input = form.querySelector('input')!;
  input.value = file.tags.join(', ');
  const dialog = openDialog({
    title: 'Nhãn',
    subtitle: file.filename,
    body: form,
    footer: [dialogButton('Huỷ', { onClick: () => dialog.close() }), dialogButton('Lưu', { variant: 'primary', type: 'submit', form: form.id })],
  });
  form.addEventListener('submit', (ev) => {
    ev.preventDefault();
    dialog.close('ok');
  });
  if ((await dialog.closed) !== 'ok') return;
  try {
    await driveApi.updateFile(file.id, { tags: splitTags(input.value) });
    changed();
  } catch (err) {
    fail('Không lưu được nhãn', err);
  }
}

/** Index a file for the first time, or again with chosen options. Progress arrives through runs.onRunChange. */
export async function process(file: DriveFileDetail): Promise<void> {
  const again = file.search.state === 'searchable' || file.search.state === 'excluded';
  const config = again ? await askReprocessOptions([file]) : {};
  if (config) await startProcessing(file.id, file.version, file.filename, config);
}

/** Pick a file and add it as the next version. `status` shows progress; '' clears it. */
export function uploadVersion(file: DriveFileDetail, status: (text: string, cancel?: () => void) => void, done: () => void): void {
  const input = document.createElement('input');
  input.type = 'file';
  if (file.extension) input.accept = `.${file.extension}`;
  input.addEventListener('change', async () => {
    const picked = input.files?.[0];
    if (!picked) return;
    const abort = new AbortController();
    const cancel = () => abort.abort();
    status('Đang tải phiên bản mới… 0%', cancel);
    try {
      const updated = await driveApi.uploadVersion(file.id, picked, {
        signal: abort.signal,
        onProgress: (loaded, total) => status(`Đang tải phiên bản mới… ${Math.round((loaded / total) * 100)}%`, cancel),
      });
      status('');
      toast(updated.version === file.version ? 'Nội dung giống bản hiện tại, không tạo phiên bản mới' : 'Đã tải lên phiên bản mới', 'ok');
      refreshSummary();
      done();
      if (updated.auto_index && updated.search.state === 'not_indexed') startProcessing(updated.id, updated.version, updated.filename);
    } catch (err) {
      status('');
      if ((err as Error).name !== 'AbortError') fail('Không tải lên được', err);
    }
  });
  input.click();
}

export async function trash(file: DriveFileDetail): Promise<void> {
  // Read again: a translation may have been made since the page was drawn.
  const { has_translation: translated } = await driveApi.file(file.id).catch(() => file);
  const sure = await confirmDialog({
    title: 'Chuyển vào thùng rác?',
    message: `“${file.filename}” và mọi phiên bản sẽ vào thùng rác. Bạn khôi phục được từ đó.${translated ? ' Bản dịch tiếng Việt của tệp cũng vào theo.' : ''}`,
    confirmLabel: 'Chuyển vào thùng rác',
    destructive: true,
  });
  if (!sure) return;
  const path = `/documents/${encodeURIComponent(file.id)}`;
  try {
    await apiFetch(path, { method: 'DELETE' });
  } catch (err) {
    return fail('Không chuyển được vào thùng rác', err);
  }
  refreshSummary();
  navigate(file.folder_id ? links.folder(file.folder_id) : links.drive(), { replace: true });
  toast(`Đã chuyển “${file.filename}” vào thùng rác`, 'ok', {
    action: {
      label: 'Hoàn tác',
      onClick: async () => {
        try {
          await apiFetch(`${path}/restore`, { method: 'POST' });
          refreshSummary();
          navigate(links.preview(file.id));
        } catch (err) {
          fail('Không khôi phục được', err);
        }
      },
    },
  });
}
