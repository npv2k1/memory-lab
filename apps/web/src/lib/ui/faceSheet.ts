/** "Nhóm khuôn mặt" of one space (UC15): off until an administrator turns it on; groups have no names. */
import { apiFetch, blobUrl, jsonBody } from '../core/api';
import { esc } from '../core/dom';
import { links } from '../core/router';
import type { Job, Space } from '../core/types';
import { confirmDialog, dialogButton, openDialog } from './dialog';
import { errorState, skeleton } from './states';
import { toast } from './toast';

const POLL_MS = 2000;

type Box = { x: number; y: number; width: number; height: number };
type FaceFile = { id: string; version: string; filename: string; boxes: Box[]; can_remove: boolean };
type State = {
  enabled: boolean;
  available: boolean;
  can_manage: boolean;
  groups?: { id: string; name: string; files: FaceFile[] }[];
  job?: (Job & { error?: string | null }) | null;
  last_run?: { included: number; left_out: { id: string; filename: string; reason: string }[] } | null;
};

const percent = (value: number) => `${(value * 100).toFixed(2)}%`;
const running = (state: State) => ['queued', 'running'].includes(state.job?.status ?? '');

/** What an administrator agrees to before anything is switched on. */
async function confirmOn(name: string): Promise<boolean> {
  const text = document.createElement('div');
  text.className = 'ml-faces__consent';
  text.innerHTML = `
    <p>Khuôn mặt là dữ liệu sinh trắc học. Trước khi bật, hãy đọc kỹ.</p>
    <ul>
      <li><strong>Được lưu:</strong> ảnh nào, khung bao khuôn mặt trong ảnh và mã nhóm (cả khung bạn đánh dấu “Không phải người này”). Không lưu vector khuôn mặt, ảnh cắt khuôn mặt, tên, tuổi hay giới tính.</li>
      <li><strong>Nơi xử lý:</strong> ảnh của không gian này được gửi tới máy Mac của bạn để tìm và gom khuôn mặt, khi bạn bấm “Nhóm ảnh”.</li>
      <li><strong>Sự đồng ý:</strong> những người trong ảnh có thể cần đồng ý trước; hãy hỏi họ.</li>
    </ul>
    <p>Bật xong chưa có gì chạy. Tắt đi sẽ xoá ngay toàn bộ dữ liệu khuôn mặt của không gian.</p>`;
  const cancel = dialogButton('Huỷ', { onClick: () => dialog.close() });
  cancel.autofocus = true;
  const confirm = dialogButton('Tôi hiểu, bật', { variant: 'primary', onClick: () => dialog.close('ok') });
  const dialog = openDialog({ title: `Bật nhóm khuôn mặt cho “${name}”?`, body: text, footer: [cancel, confirm] });
  return (await dialog.closed) === 'ok';
}

export function openFaceSheet(space: Space): void {
  const el = document.createElement('div');
  el.className = 'ml-faces';
  el.innerHTML = skeleton(3);
  const dialog = openDialog({ title: 'Nhóm khuôn mặt', subtitle: space.name, body: el, id: 'face-sheet' });
  const url = `/drive/spaces/${encodeURIComponent(space.bank_id)}/faces`;
  const copies = new Set<string>(); // object URLs to free
  let timer = 0;
  let turn = 0; // a late answer is dropped
  let open = true;
  let drawn = '';

  dialog.closed.then(() => {
    open = false;
    clearTimeout(timer);
    copies.forEach((copy) => URL.revokeObjectURL(copy));
  });

  /** One write, then what the server says now. */
  async function send(path: string, init: RequestInit, failed: string) {
    el.querySelectorAll<HTMLButtonElement>('button').forEach((button) => (button.disabled = true));
    const mine = ++turn;
    try {
      const answer = await apiFetch<unknown>(url + path, init);
      if (!path.startsWith('/run') || init.method !== 'POST') {
        if (mine === turn && open) return draw(answer as State);
      }
    } catch (err) {
      toast(`${failed}: ${(err as Error).message}`, 'err');
    }
    drawn = '';
    await load();
  }

  async function load() {
    clearTimeout(timer);
    const mine = ++turn;
    try {
      const state = await apiFetch<State>(url);
      if (mine === turn && open) draw(state);
    } catch (err) {
      if (mine !== turn || !open) return;
      drawn = '';
      el.innerHTML = errorState('Không đọc được nhóm khuôn mặt', err, { retry: true });
      el.querySelector('[data-retry]')?.addEventListener('click', load);
    }
  }

  function status(state: State): string {
    const job = state.job;
    if (running(state)) return 'Đang nhóm ảnh… Bạn có thể đóng cửa sổ này.';
    if (job?.status === 'failed') return `Lần nhóm gần nhất không thành công, nhóm cũ được giữ nguyên. ${job.error ?? ''}`;
    if (job?.status === 'cancelled') return 'Đã huỷ lần nhóm gần nhất, nhóm cũ được giữ nguyên.';
    return state.last_run ? `Lần gần nhất đã xét ${state.last_run.included} ảnh.` : '';
  }

  function draw(state: State) {
    clearTimeout(timer);
    if (running(state)) timer = window.setTimeout(load, POLL_MS);
    const now = JSON.stringify(state);
    if (now === drawn) return; // polling must not reload the pictures or move the focus
    drawn = now;
    const groups = state.groups ?? [];
    const leftOut = state.last_run?.left_out ?? [];
    if (!state.enabled) {
      const why = !state.available
        ? 'Chưa cấu hình xử lý Apple trên máy chủ.'
        : state.can_manage
          ? 'Gom các ảnh trong không gian có vẻ cùng một người. Mặc định tắt.'
          : 'Chỉ quản trị viên mới bật được.';
      el.innerHTML = `<p class="ds-text-body">Đang tắt. ${why}</p>
        ${state.can_manage && state.available ? '<div><button type="button" class="ds-btn ds-btn--primary" data-on>Bật…</button></div>' : ''}`;
    } else {
      el.innerHTML = `
        <p class="ds-text-callout ds-fg-secondary">Nhóm do máy đoán và có thể sai: hãy xem lại trước khi dùng. Ảnh thêm sau chỉ vào nhóm khi nhóm lại.</p>
        ${
          state.can_manage
            ? `<div class="ml-faces__actions">
                ${
                  running(state)
                    ? '<button type="button" class="ds-btn ds-btn--secondary" data-cancel>Huỷ</button>'
                    : `<button type="button" class="ds-btn ds-btn--primary" data-run${state.available ? '' : ' disabled'}>${state.last_run ? 'Nhóm lại' : 'Nhóm ảnh'}</button>`
                }
                <button type="button" class="ds-btn ds-btn--ghost" data-off>Tắt và xoá dữ liệu…</button>
              </div>
              <p class="ds-text-callout" role="status">${esc(status(state))}</p>`
            : ''
        }
        ${
          leftOut.length
            ? `<details class="ds-text-callout"><summary>${leftOut.length} ảnh không được nhóm trong lần gần nhất</summary>
                <p class="ds-fg-secondary">Máy chỉ so được các ảnh nằm trong cùng một lần gửi (tối đa 50 ảnh), nên ảnh còn lại được bỏ ra thay vì đoán.</p>
                <ul>${leftOut.map((row) => `<li>${esc(row.filename)}: ${esc(row.reason)}</li>`).join('')}</ul></details>`
            : ''
        }
        ${groups.length ? '' : '<p class="ds-text-body ds-fg-secondary">Chưa có nhóm nào. Một nhóm cần ít nhất hai ảnh.</p>'}
        ${groups
          .map(
            (group) => `<section><h3 class="ml-section-label">${esc(group.name)} · ${group.files.length} ảnh</h3>
              <ul class="ml-faces__grid">${group.files
                .map(
                  (file) => `<li>
                    <a href="${links.preview(file.id, { v: file.version })}">
                      <span class="ml-faces__photo" data-photo="${esc(file.id)}" data-version="${esc(file.version)}">${file.boxes
                        .map(
                          (box) => `<i aria-hidden="true" style="left:${percent(box.x)};top:${percent(box.y)};width:${percent(box.width)};height:${percent(box.height)}"></i>`,
                        )
                        .join('')}</span>
                      <span class="ds-text-callout ml-faces__name">${esc(file.filename)}</span>
                    </a>
                    ${
                      file.can_remove
                        ? `<button type="button" class="ds-btn ds-btn--ghost ds-btn--sm" data-remove="${esc(file.id)}" data-group="${esc(group.id)}" aria-label="Không phải người này: ${esc(file.filename)}">Không phải người này</button>`
                        : ''
                    }
                  </li>`,
                )
                .join('')}</ul></section>`,
          )
          .join('')}`;
    }
    bind();
    void pictures();
  }

  function bind() {
    el.querySelector('[data-on]')?.addEventListener('click', async () => {
      if (await confirmOn(space.name)) await send('', jsonBody('PUT', { enabled: true, confirmed: true }), 'Không bật được');
    });
    el.querySelector('[data-off]')?.addEventListener('click', async () => {
      const sure = await confirmDialog({
        title: 'Tắt nhóm khuôn mặt?',
        message: `Mọi nhóm và khung khuôn mặt đã lưu của “${space.name}” bị xoá ngay. Ảnh không thay đổi.`,
        confirmLabel: 'Tắt và xoá',
        destructive: true,
      });
      if (sure) await send('', jsonBody('PUT', { enabled: false }), 'Không tắt được');
    });
    el.querySelector('[data-run]')?.addEventListener('click', () => send('/run', { method: 'POST' }, 'Không bắt đầu được'));
    el.querySelector('[data-cancel]')?.addEventListener('click', () => send('/run', { method: 'DELETE' }, 'Không huỷ được'));
    el.querySelectorAll<HTMLButtonElement>('[data-remove]').forEach((button) => {
      button.addEventListener('click', () =>
        send(`/groups/${button.dataset.group}/files/${encodeURIComponent(button.dataset.remove!)}`, { method: 'DELETE' }, 'Không bỏ được'),
      );
    });
  }

  /** One after another; a format the browser cannot show (HEIC) leaves the plain box. */
  async function pictures() {
    for (const holder of el.querySelectorAll<HTMLElement>('[data-photo]')) {
      if (!open || !holder.isConnected) return;
      try {
        const src = await blobUrl(holder.dataset.photo!, holder.dataset.version!);
        if (src.startsWith('blob:')) copies.add(src);
        const image = new Image();
        image.alt = '';
        image.src = src;
        await image.decode();
        holder.prepend(image);
        holder.classList.add('is-loaded');
      } catch {
        /* the file name stands below */
      }
    }
  }

  void load();
}
