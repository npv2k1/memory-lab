/** "Sổ chi tiêu" in the side panel: an invoice draft, written only on the confirm button (UC8). */
import { apiFetch, ApiError, jsonBody } from '../core/api';
import { esc } from '../core/dom';
import { formatNumber } from '../core/format';
import type { FieldValue } from '../core/types';
import { confirmDialog, dialogButton, openDialog } from '../ui/dialog';
import { toast } from '../ui/toast';
import { REASONS } from './insights';

const POLL_MS = 2000;

type Record_ = {
  state: 'sending' | 'recorded' | 'unknown' | 'failed';
  attempt: number;
  amount: number;
  date: string;
  account_name: string;
  category_name: string;
  error: string | null;
  manual: boolean;
};
type State = { available: boolean; version: string; record: Record_ | null };
type Option = { id: string; name: string };
type Similar = { file_id: string; filename: string; state: string };
type Draft = {
  version: string;
  filename: string;
  values: { amount: number | null; date: string; seller: string; note: string; account_id: string; category_id: string };
  source: { total: FieldValue | null; date: FieldValue | null; seller: FieldValue | null };
  needs_review: string[];
  accounts: Option[];
  categories: Option[];
  previous: { state: string; amount: number; date: string }[];
  record: Record_ | null;
};

export type ExpenseHost = { fileId: string; isCurrent: () => boolean };

const day = (iso: string) => iso.split('-').reverse().join('/');
const money = (amount: number) => `${formatNumber(amount)} đ`;
const RESEND_WARNING = 'Sổ chỉ tự chặn giao dịch trùng trong vài phút: hãy mở sổ kiểm tra trước khi gửi lại.';

/** What the document itself says, under the input it fills. */
function said(field: FieldValue | null): string {
  // An amount or date the text does not hold comes without any value.
  if (!field || (field.value === null && !field.raw && !field.in_source)) return 'Trong tài liệu: không thấy';
  const value = field.value ?? field.raw ?? '–';
  const currency = field.currency ? ` ${field.currency}` : '';
  const page = field.page === null ? '' : ` · trang ${field.page}`;
  const shown = `${typeof value === 'number' ? formatNumber(value) : value}${currency}`;
  return field.in_source ? `Trong tài liệu: ${shown}${page}` : `Máy đọc là ${shown}, nhưng không thấy trong chữ của tài liệu`;
}

function options(list: Option[], chosen: string): string {
  return `<option value="">Chọn…</option>${list
    .map((o) => `<option value="${esc(o.id)}" ${o.id === chosen ? 'selected' : ''}>${esc(o.name)}</option>`)
    .join('')}`;
}

function row(name: string, label: string, control: string, hint = ''): string {
  return `<label class="ds-field__label" for="expense-${name}">${label}</label>${control}
    ${hint ? `<span class="ds-text-callout ds-fg-secondary">${esc(hint)}</span>` : ''}`;
}

function input(name: string, type: string, value: string, extra = ''): string {
  return `<input id="expense-${name}" name="${name}" class="ds-input" type="${type}" value="${esc(value)}" autocomplete="off" ${extra} />`;
}

async function draftDialog(url: string, draft: Draft): Promise<void> {
  const { values, source } = draft;
  const form = document.createElement('form');
  form.className = 'ds-field';
  const reasons = draft.needs_review.length
    ? `<div class="fp-review ds-text-callout" role="status"><span class="ds-text-callout-em">Cần xem lại</span>
        <ul>${draft.needs_review.map((code) => `<li>${esc(REASONS[code] ?? code)}</li>`).join('')}</ul></div>`
    : '';
  const confirm = draft.needs_review.length
    ? '<label class="ds-check ds-text-body"><input type="checkbox" class="ds-checkbox" name="confirmed" /> Tôi đã đối chiếu và xác nhận số tiền đồng ở trên</label>'
    : '';
  const earlier = draft.previous.length
    ? `<div class="fp-review ds-text-callout" role="status"><span class="ds-text-callout-em">Phiên bản khác của tệp đã được ghi (hoặc có thể đã ghi)</span>
        <ul>${draft.previous.map((p) => `<li>${esc(money(p.amount))} ngày ${esc(day(p.date))}</li>`).join('')}</ul></div>
       <label class="ds-check ds-text-body"><input type="checkbox" class="ds-checkbox" name="again" /> Vẫn ghi thêm một giao dịch</label>`
    : '';
  form.innerHTML = `${reasons}${earlier}
    ${row('amount', 'Số tiền (đồng)', input('amount', 'number', String(values.amount ?? ''), 'min="1" step="1" inputmode="numeric"'), said(source.total))}
    ${confirm}
    ${row('date', 'Ngày', input('date', 'date', values.date), said(source.date))}
    ${row('seller', 'Người bán', input('seller', 'text', values.seller, 'maxlength="255"'), said(source.seller))}
    ${row('account', 'Tài khoản', `<select id="expense-account" name="account" class="ds-select">${options(draft.accounts, values.account_id)}</select>`)}
    ${row('category', 'Danh mục chi', `<select id="expense-category" name="category" class="ds-select">${options(draft.categories, values.category_id)}</select>`)}
    ${row('note', 'Ghi chú', input('note', 'text', values.note, 'maxlength="255"'))}
    <div data-similar></div>
    <p class="ds-text-callout fp-danger" role="alert" data-error hidden></p>`;
  form.addEventListener('submit', (ev) => ev.preventDefault()); // Enter must not write anything
  const field = (name: string) => form.elements.namedItem(name) as HTMLInputElement | null;
  const likeness = form.querySelector<HTMLElement>('[data-similar]')!;
  field('amount')!.addEventListener('input', () => {
    const box = field('confirmed');
    if (box) box.checked = false; // it was for the amount that stood here
  });
  for (const name of ['amount', 'date', 'seller']) {
    field(name)!.addEventListener('input', () => likeness.replaceChildren()); // about the values that stood here
  }
  const warn = (similar: Similar[]) => {
    const files = similar.map(
      (s) => `<li>${esc(s.filename)}${s.state === 'recorded' ? '' : ' (chưa rõ đã ghi hay chưa)'}</li>`,
    );
    likeness.innerHTML = `<div class="fp-review ds-text-callout" role="alert"><span class="ds-text-callout-em">Có vẻ hóa đơn này đã được ghi từ tệp khác (cùng số tiền, ngày và người bán, hoặc cùng nội dung tệp)</span>
        <ul>${files.join('')}</ul></div>
      <label class="ds-check ds-text-body"><input type="checkbox" class="ds-checkbox" name="similar" /> Vẫn ghi thêm giao dịch này</label>`;
    field('similar')!.focus();
  };
  const problem = form.querySelector<HTMLElement>('[data-error]')!;
  const fail = (text: string) => {
    problem.textContent = text;
    problem.hidden = false;
  };

  const send = dialogButton('Ghi vào sổ chi tiêu', { variant: 'primary', onClick: submit });
  const dialog = openDialog({
    title: 'Bản nháp giao dịch chi',
    subtitle: `Từ tệp “${draft.filename}”. Chưa ghi gì cả: đối chiếu từng giá trị rồi bấm ghi.`,
    body: form,
    footer: [dialogButton('Huỷ', { onClick: () => dialog.close() }), send],
  });

  async function submit() {
    const amount = Number(field('amount')!.value);
    if (!Number.isInteger(amount) || amount < 1) return fail('Nhập số tiền đồng, là số nguyên lớn hơn 0.');
    if (!field('date')!.value) return fail('Chọn ngày.');
    if (!field('account')!.value || !field('category')!.value) return fail('Chọn tài khoản và danh mục.');
    const confirmed = field('confirmed');
    if (confirmed && !confirmed.checked) return fail('Đánh dấu xác nhận số tiền trước khi ghi.');
    const again = field('again');
    if (again && !again.checked) return fail('Đánh dấu nếu vẫn muốn ghi thêm một giao dịch.');
    const similar = field('similar');
    if (similar && !similar.checked) return fail('Đánh dấu nếu vẫn muốn ghi thêm giao dịch này.');
    send.disabled = true;
    problem.hidden = true;
    try {
      const answer = await apiFetch<{ record: Record_ | null; similar?: Similar[] }>(
        url,
        jsonBody('POST', {
          version: draft.version,
          amount,
          date: field('date')!.value,
          seller: field('seller')!.value,
          note: field('note')!.value,
          account_id: field('account')!.value,
          category_id: field('category')!.value,
          confirmed_amount: confirmed ? amount : null,
          acknowledge_previous: Boolean(again),
          acknowledge_similar: Boolean(similar),
        }),
      );
      if (!answer.record) {
        send.disabled = false;
        return warn(answer.similar ?? []); // nothing was written
      }
      dialog.close('ok');
      if (answer.record.state === 'recorded') toast('Đã ghi vào sổ chi tiêu', 'ok');
    } catch (err) {
      send.disabled = false;
      fail((err as Error).message);
    }
  }
  await dialog.closed;
}

export function createExpense(host: ExpenseHost) {
  const url = `/drive/files/${encodeURIComponent(host.fileId)}/expense`;
  const el = document.createElement('div');
  el.className = 'fp-section fp-expense';
  el.hidden = true;
  let state: State | null = null;
  let failure = ''; // of the last state request; what was known before stays on the page
  let busy = false;
  let dead = false;
  let timer = 0;
  let seq = 0;
  let pending: AbortController | null = null; // the request under way

  const button = (action: string, label: string) =>
    `<button type="button" class="ds-btn ds-btn--secondary ds-btn--sm" data-expense="${action}" ${busy ? 'disabled' : ''}>${label}</button>`;

  function body(record: Record_ | null): string {
    const what = record ? `${esc(money(record.amount))} ngày ${esc(day(record.date))}` : '';
    const reason = record?.error ? `<span class="ds-text-callout ds-fg-secondary">${esc(record.error)}</span>` : '';
    switch (record?.state) {
      case 'recorded':
        return `<span class="ds-text-body">Đã ghi ${what} · ${esc(record.account_name)} · ${esc(record.category_name)}</span>
          ${record.manual ? '<span class="ds-text-callout ds-fg-secondary">Bạn xác nhận là đã có trong sổ.</span>' : ''}`;
      case 'sending':
        return `<p class="ds-text-callout ds-fg-secondary" role="status">Đang gửi ${what}…</p>`;
      case 'unknown':
        return `<p class="ds-text-callout fp-danger" role="alert">Chưa rõ đã ghi hay chưa: ${what}.</p>${reason}
          <span class="ds-text-callout ds-fg-secondary">Mở sổ chi tiêu kiểm tra. Có giao dịch này thì chọn “Đã ghi”; chỉ “Gửi lại” khi không thấy.</span>
          <div class="ds-cluster">${button('recorded', 'Đã ghi')}${button('resend', 'Gửi lại')}</div>
          <span class="ds-text-callout ds-fg-secondary">${RESEND_WARNING}</span>`;
      case 'failed':
        return `<p class="ds-text-callout fp-danger" role="alert">Chưa ghi được.</p>${reason}${button('draft', 'Soạn lại…')}`;
      default:
        return button('draft', 'Ghi vào sổ chi tiêu…');
    }
  }

  /** The first button of the section, else the section, so that focus is not lost when it is redrawn. */
  function focus() {
    el.tabIndex = -1;
    (el.querySelector<HTMLElement>('[data-expense]:not(:disabled)') ?? el).focus({ preventScroll: true });
  }

  function draw() {
    const show = host.isCurrent() && (state ? state.available : Boolean(failure));
    const held = el.contains(document.activeElement);
    el.hidden = !show;
    const problem = failure
      ? `<p class="ds-text-callout fp-danger" role="alert">Không tải được trạng thái sổ chi tiêu: ${esc(failure)}</p>${button('reload', 'Tải lại')}`
      : '';
    el.innerHTML = show ? `<h3 class="ml-section-label">Sổ chi tiêu</h3>${state ? body(state.record) : ''}${problem}` : '';
    if (held) focus();
  }

  async function load() {
    const request = ++seq;
    window.clearTimeout(timer);
    let next: State | null = state;
    let problem = '';
    try {
      pending?.abort();
      pending = new AbortController();
      next = await apiFetch<State>(url, { signal: pending.signal });
    } catch (err) {
      // 404: an older server, or the file is no longer there for the caller.
      if ((err as ApiError).status === 404) next = null;
      else problem = (err as Error).message;
    }
    if (dead || request !== seq) return;
    state = next;
    failure = problem;
    draw();
    if (state?.record?.state === 'sending') timer = window.setTimeout(load, POLL_MS);
  }

  el.addEventListener('click', async (ev) => {
    const action = (ev.target as Element).closest<HTMLElement>('[data-expense]')?.dataset.expense;
    if (!action || busy) return;
    if (action === 'reload') return load();
    const record = state!.record;
    if (action === 'resend') {
      const sure = await confirmDialog({
        title: 'Gửi lại giao dịch?',
        message: `${RESEND_WARNING} Chỉ gửi lại khi không thấy giao dịch này, nếu không sổ có thể bị ghi hai lần.`,
        confirmLabel: 'Gửi lại',
        destructive: true,
      });
      if (!sure) return;
    }
    busy = true;
    draw();
    try {
      if (action === 'draft') {
        const draft = await apiFetch<Draft>(`${url}/draft`);
        busy = false;
        if (dead || !host.isCurrent()) return; // the user is looking at another file by now
        draw();
        await draftDialog(url, draft);
        await load(); // whatever happened in there, show what the server now holds
        if (!dead) focus();
        return;
      }
      await apiFetch(`${url}/resolve`, jsonBody('POST', { version: state!.version, attempt: record!.attempt, action }));
    } catch (err) {
      toast((err as Error).message, 'err');
    }
    busy = false;
    await load();
    if (!dead) focus();
  });

  return {
    el,
    reload: load,
    destroy() {
      dead = true;
      pending?.abort();
      window.clearTimeout(timer);
    },
  };
}
