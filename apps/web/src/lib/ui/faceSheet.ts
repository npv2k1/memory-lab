/** "Nhóm khuôn mặt" of one space (UC15): off until an administrator turns it on; groups have no names. */
import { apiFetch, ApiError, blobUrl, jsonBody } from '../core/api';
import { esc } from '../core/dom';
import { links } from '../core/router';
import type { Space } from '../core/types';
import { confirmDialog, dialogButton, openDialog } from './dialog';
import { skeleton } from './states';
import { toast } from './toast';

const POLL_MS = 2000;

type Box = { x: number; y: number; width: number; height: number };
type FaceFile = { id: string; version: string; filename: string; boxes: Box[]; can_remove: boolean };
type Group = { id: string; name: string; files: FaceFile[] };
type State = {
  enabled: boolean;
  available: boolean;
  can_manage: boolean;
  groups?: Group[];
  job?: { id: string; status: string; error: string | null } | null;
  last_run?: { included: number; limited: boolean; left_out: { id: string; filename: string; reason: string }[] } | null;
};

const percent = (value: number) => `${(value * 100).toFixed(2)}%`;
const running = (state: State) => ['queued', 'running'].includes(state.job?.status ?? '');

/** Only a conflict or a refusal carries a message written for people. */
function reasonOf(err: unknown): string {
  const status = err instanceof ApiError ? err.status : 0;
  if (status === 0) return 'Không kết nối được máy chủ';
  if (status === 403) return 'Bạn không có quyền làm việc này';
  if (status === 404) return 'Mục này không còn nữa';
  if (status === 409) return (err as Error).message;
  return 'Máy chủ gặp lỗi, hãy thử lại';
}

/** What an administrator agrees to before anything is switched on. */
async function confirmOn(name: string): Promise<boolean> {
  const text = document.createElement('div');
  text.className = 'ml-faces__consent';
  text.innerHTML = `
    <p>Khuôn mặt là dữ liệu sinh trắc học. Trước khi bật, hãy đọc kỹ.</p>
    <ul>
      <li><strong>Được lưu:</strong> ảnh nào, khung bao khuôn mặt trong ảnh và mã nhóm (cả khung bạn đánh dấu “Không phải người này”). Không lưu vector khuôn mặt, ảnh cắt khuôn mặt, tên, tuổi hay giới tính.</li>
      <li><strong>Nơi xử lý:</strong> khi bạn bấm “Nhóm ảnh”, ảnh của không gian này được thu nhỏ, bỏ EXIF và gửi tới máy Mac của bạn để tìm và gom khuôn mặt. Ảnh chưa chuyển đổi được (HEIC) không được gửi.</li>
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
  el.tabIndex = -1;
  // Built once: the status line stays for screen readers, and buttons keep the focus across updates.
  el.innerHTML = `
    <p class="ds-text-body" role="status" data-status>Đang tải…</p>
    <p class="ds-text-callout ds-fg-secondary" data-intro hidden></p>
    <div class="ml-faces__actions">
      <button type="button" class="ds-btn ds-btn--primary" data-on hidden>Bật…</button>
      <button type="button" class="ds-btn ds-btn--primary" data-run hidden>Nhóm ảnh</button>
      <button type="button" class="ds-btn ds-btn--secondary" data-cancel hidden>Huỷ</button>
      <button type="button" class="ds-btn ds-btn--ghost" data-off hidden>Tắt và xoá dữ liệu…</button>
      <button type="button" class="ds-btn ds-btn--secondary" data-retry hidden>Thử lại</button>
    </div>
    <p class="ds-text-callout ds-fg-secondary" data-why hidden></p>
    <div data-left></div>
    <div class="ml-faces" data-groups>${skeleton(3)}</div>`;
  const part = (name: string) => el.querySelector<HTMLElement>(`[data-${name}]`)!;
  const button = (name: string) => el.querySelector<HTMLButtonElement>(`[data-${name}]`)!;

  const dialog = openDialog({ title: 'Nhóm khuôn mặt', subtitle: space.name, body: el, id: 'face-sheet' });
  const url = `/drive/spaces/${encodeURIComponent(space.bank_id)}/faces`;
  const copies = new Set<string>(); // object URLs to free
  let timer = 0;
  let turn = 0; // a late answer is dropped
  let open = true;
  let busy = false;
  let groups: Group[] = [];
  const drawn: { left: string | null; groups: string | null } = { left: null, groups: null }; // null: not drawn yet

  dialog.closed.then(() => {
    open = false;
    clearTimeout(timer);
    copies.forEach((copy) => URL.revokeObjectURL(copy));
  });

  /** Put the focus back on what was used, or near it when that is gone. */
  function refocus(key: string) {
    if (!open || document.querySelector('dialog:last-of-type') !== dialog.el) return;
    const found = [key, '[data-run]', '[data-cancel]', '[data-on]', '[data-off]', '[data-retry]']
      .map((selector) => el.querySelector<HTMLButtonElement>(selector))
      .find((item) => item && !item.hidden && !item.disabled);
    (found ?? el).focus();
  }

  const keyOf = (item: Element | null): string => {
    if (!(item instanceof HTMLElement) || !el.contains(item)) return '';
    if (item.dataset.remove) return `[data-remove="${item.dataset.remove}"][data-group="${item.dataset.group}"]`;
    const name = ['on', 'run', 'cancel', 'off', 'retry'].find((n) => item.hasAttribute(`data-${n}`));
    return name ? `[data-${name}]` : '';
  };

  /** One write, then what the server says now. */
  async function send(key: string, path: string, init: RequestInit, failed: string) {
    if (busy) return;
    busy = true;
    clearTimeout(timer);
    turn++;
    el.setAttribute('aria-busy', 'true');
    try {
      await apiFetch<unknown>(url + path, init);
    } catch (err) {
      toast(`${failed}: ${reasonOf(err)}`, 'err');
    }
    await load();
    busy = false;
    el.removeAttribute('aria-busy');
    refocus(key);
  }

  async function load() {
    clearTimeout(timer);
    const mine = ++turn;
    try {
      const state = await apiFetch<State>(url);
      if (mine === turn && open) draw(state);
    } catch (err) {
      if (mine !== turn || !open) return;
      part('status').textContent = `Không đọc được nhóm khuôn mặt: ${reasonOf(err)}`;
      for (const name of ['on', 'run', 'cancel', 'off']) button(name).hidden = true;
      button('retry').hidden = false;
      for (const name of ['intro', 'why']) part(name).hidden = true;
      part('left').replaceChildren();
      part('groups').replaceChildren();
      drawn.left = drawn.groups = null;
    }
  }

  function statusOf(state: State): string {
    if (!state.enabled) {
      if (!state.can_manage) return 'Đang tắt. Chỉ quản trị viên mới bật được.';
      return 'Đang tắt. Gom các ảnh trong không gian có vẻ cùng một người.';
    }
    if (!state.can_manage) return '';
    const job = state.job;
    if (running(state)) return 'Đang nhóm ảnh… Bạn có thể đóng cửa sổ này.';
    if (job?.status === 'failed') return `Lần nhóm gần nhất không thành công, nhóm cũ được giữ nguyên. ${job.error ?? ''}`;
    if (job?.status === 'cancelled') return 'Đã huỷ lần nhóm gần nhất, nhóm cũ được giữ nguyên.';
    return state.last_run ? `Lần gần nhất đã so ${state.last_run.included} ảnh.` : 'Đã bật, chưa nhóm lần nào.';
  }

  const text = (name: string, value: string) => {
    const line = part(name);
    line.hidden = !value && name !== 'status';
    if (line.textContent !== value) line.textContent = value; // an unchanged line is not read out again
  };

  function draw(state: State) {
    clearTimeout(timer);
    if (running(state)) timer = window.setTimeout(refresh, POLL_MS);
    groups = state.groups ?? [];
    text('status', statusOf(state));
    text(
      'intro',
      !state.enabled
        ? ''
        : `Nhóm do máy đoán và có thể sai: hãy xem lại trước khi dùng. Ảnh thêm sau chỉ vào nhóm khi nhóm lại.${
            state.can_manage ? '' : ' Có thể không phải ảnh nào cũng đã được so sánh.'
          }`,
    );
    text('why', state.can_manage && !state.available ? 'Chưa cấu hình xử lý Apple trên máy chủ nên không bật hay nhóm được.' : '');
    button('retry').hidden = true;
    button('on').hidden = state.enabled || !state.can_manage;
    button('run').hidden = !state.enabled || !state.can_manage || running(state);
    button('cancel').hidden = !state.enabled || !state.can_manage || !running(state);
    button('off').hidden = !state.enabled || !state.can_manage;
    button('on').disabled = button('run').disabled = !state.available;
    button('run').textContent = state.last_run ? 'Nhóm lại' : 'Nhóm ảnh';
    drawLeftOut(state);
    drawGroups(state);
  }

  /** A poll: the focus stays where it is, unless what held it went away. */
  async function refresh() {
    const key = keyOf(document.activeElement);
    await load();
    const now = document.activeElement;
    if (key && (now === document.body || (now instanceof HTMLButtonElement && now.hidden))) refocus(key);
  }

  function drawLeftOut(state: State) {
    const rows = state.last_run?.left_out ?? [];
    const html = rows.length
      ? `<details class="ds-text-callout"><summary>${rows.length} ảnh không được nhóm trong lần gần nhất</summary>
          ${state.last_run!.limited ? '<p class="ds-fg-secondary">Máy chỉ so được các ảnh nằm trong cùng một lần gửi (tối đa 50 ảnh), nên ảnh còn lại được bỏ ra thay vì đoán.</p>' : ''}
          <ul>${rows.map((row) => `<li>${esc(row.filename)}: ${esc(row.reason)}</li>`).join('')}</ul></details>`
      : '';
    if (html === drawn.left) return;
    drawn.left = html;
    part('left').innerHTML = html;
  }

  function drawGroups(state: State) {
    const empty = state.enabled && !groups.length ? '<p class="ds-text-body ds-fg-secondary">Chưa có nhóm nào. Một nhóm cần ít nhất hai ảnh.</p>' : '';
    const html = empty + groups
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
      .join('');
    if (html === drawn.groups) return; // the pictures are not loaded again
    drawn.groups = html;
    part('groups').innerHTML = html;
    void pictures();
  }

  /** One after another; a format the browser cannot show (HEIC) leaves the plain box. */
  async function pictures() {
    for (const holder of el.querySelectorAll<HTMLElement>('[data-photo]')) {
      if (!open) return;
      if (!holder.isConnected) continue;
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

  el.addEventListener('click', async (event) => {
    const target = (event.target as Element).closest('button');
    if (!target || busy) return;
    const key = keyOf(target);
    if (target.hasAttribute('data-retry')) {
      await load();
      refocus(key);
    } else if (target.hasAttribute('data-on')) {
      if (await confirmOn(space.name)) await send(key, '', jsonBody('PUT', { enabled: true, confirmed: true }), 'Không bật được');
    } else if (target.hasAttribute('data-off')) {
      const sure = await confirmDialog({
        title: 'Tắt nhóm khuôn mặt?',
        message: `Mọi nhóm và khung khuôn mặt đã lưu của “${space.name}” bị xoá ngay. Ảnh không thay đổi.`,
        confirmLabel: 'Tắt và xoá',
        destructive: true,
      });
      if (sure) await send(key, '', jsonBody('PUT', { enabled: false }), 'Không tắt được');
    } else if (target.hasAttribute('data-run')) {
      await send(key, '/run', { method: 'POST' }, 'Không bắt đầu được');
    } else if (target.hasAttribute('data-cancel')) {
      await send(key, '/run', { method: 'DELETE' }, 'Không huỷ được');
    } else if (target.dataset.remove) {
      const { remove, group } = target.dataset;
      const sure = await confirmDialog({
        title: 'Đưa ảnh ra khỏi nhóm?',
        message: 'Khuôn mặt này trong ảnh sẽ không được xếp vào nhóm nào ở mọi lần nhóm sau, cho đến khi tắt tính năng. Ảnh không thay đổi.',
        confirmLabel: 'Đưa ra khỏi nhóm',
        destructive: true,
      });
      if (sure) await send(key, '/remove', jsonBody('POST', { group_id: group, file_id: remove }), 'Không bỏ được');
    }
  });

  void load();
}
