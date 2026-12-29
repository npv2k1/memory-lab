/** "Phân tích" in the side panel: fields to check, summary, suggested tags and quick data (UC6, UC7, UC9). */
import { ApiError } from '../core/api';
import { esc } from '../core/dom';
import { formatNumber } from '../core/format';
import { driveApi, type FieldValue, type InsightState, type Insights } from '../core/types';
import { skeleton } from '../ui/states';
import { toast } from '../ui/toast';

const POLL_MS = 2000;

const TYPES: Record<string, string> = { hoa_don: 'Hóa đơn', hop_dong: 'Hợp đồng', bien_lai: 'Biên lai', khac: 'Khác' };
const FIELDS: Record<string, string> = {
  invoice_number: 'Số hóa đơn',
  receipt_number: 'Số biên lai',
  contract_number: 'Số hợp đồng',
  date: 'Ngày lập',
  signed_date: 'Ngày ký',
  effective_date: 'Hiệu lực từ',
  end_date: 'Hết hạn',
  seller: 'Đơn vị bán',
  buyer: 'Người mua',
  payer: 'Người nộp',
  payee: 'Người nhận',
  party_a: 'Bên A',
  party_b: 'Bên B',
  subject: 'Nội dung',
  description: 'Lý do',
  total: 'Tổng tiền',
  tax: 'Thuế',
  discount: 'Giảm giá',
};
const MONEY = new Set(['total', 'tax', 'discount', 'amount']);
export const REASONS: Record<string, string> = {
  total_mismatch: 'Tổng các dòng không khớp tổng tiền',
  missing_lines: 'Không đọc được dòng hàng nào',
  foreign_currency: 'Số tiền là ngoại tệ, không quy đổi ra đồng',
  unclear_date: 'Có ngày không hợp lệ hoặc không rõ',
  unclear_amount: 'Có số tiền không rõ',
  missing_total: 'Không thấy tổng tiền',
  empty_cell: 'Bảng có ô trống, có thể máy đọc sót chữ số',
  value_not_in_source: 'Có giá trị không thấy trong tài liệu',
  partial: 'Chỉ đọc được một phần tài liệu',
};
export const LANGUAGES: Record<string, string> = {
  vi: 'Tiếng Việt', en: 'Tiếng Anh', ar: 'Tiếng Ả Rập', de: 'Tiếng Đức', es: 'Tiếng Tây Ban Nha', fr: 'Tiếng Pháp',
  hi: 'Tiếng Hindi', id: 'Tiếng Indonesia', it: 'Tiếng Ý', ja: 'Tiếng Nhật', ko: 'Tiếng Hàn', nl: 'Tiếng Hà Lan',
  pl: 'Tiếng Ba Lan', pt: 'Tiếng Bồ Đào Nha', ru: 'Tiếng Nga', th: 'Tiếng Thái', tr: 'Tiếng Thổ Nhĩ Kỳ',
  uk: 'Tiếng Ukraina', 'zh-Hans': 'Tiếng Trung giản thể', 'zh-Hant': 'Tiếng Trung phồn thể',
};
const QUICK = [
  ['dates', 'Ngày'],
  ['money', 'Số tiền'],
  ['phones', 'Điện thoại'],
  ['emails', 'Email'],
  ['addresses', 'Địa chỉ'],
] as const;

export type InsightsHost = {
  fileId: string;
  version: () => string; // the one being viewed
  isCurrent: () => boolean;
  canEdit: () => boolean;
  tags: () => string[];
  addTag: (tag: string) => Promise<void>;
  analyzed?: () => void; // another analysis is finished: what hangs on it may change
};

function shown(name: string, field: FieldValue): string {
  const badge = (tone: string, label: string) => ` <span class="ds-badge ds-badge--${tone} ds-badge--pill">${label}</span>`;
  let text = '–';
  if (typeof field.value === 'number') text = formatNumber(field.value) + (MONEY.has(name) ? ' đ' : '');
  else if (field.value !== null) text = field.value;
  else if (field.raw) {
    // No value: what was read, as it was written, never with "đ".
    text = field.currency ? `${Number.isFinite(Number(field.raw)) ? formatNumber(Number(field.raw)) : field.raw} ${field.currency}` : field.raw;
  }
  const page = field.page === null ? '' : ` <span class="ds-fg-secondary">· trang ${field.page}</span>`;
  let note = '';
  if (field.value === null && field.raw && !field.currency) note = badge('red', 'không rõ');
  else if (!field.in_source) note = badge('red', 'không thấy trong tài liệu');
  else if (field.verified === false) note = badge('red', 'chưa đối chiếu được');
  return `${esc(text)}${page}${note}`;
}

function record(data: Insights, host: InsightsHost): string {
  const parts: string[] = [];
  if (data.needs_review.length) {
    parts.push(`<div class="fp-review ds-text-callout" role="status"><span class="ds-text-callout-em">Cần xem lại</span>
      <ul>${data.needs_review.map((code) => `<li>${esc(REASONS[code] ?? code)}</li>`).join('')}</ul></div>`);
  }
  const rows: [string, string][] = data.doc_type ? [['Loại', esc(TYPES[data.doc_type] ?? data.doc_type)]] : [];
  if (data.language) rows.push(['Ngôn ngữ', esc(LANGUAGES[data.language] ?? data.language)]);
  for (const [name, field] of Object.entries(data.fields)) rows.push([FIELDS[name] ?? name, shown(name, field)]);
  if (rows.length) {
    parts.push(`<dl class="ds-text-body fp-facts">${rows.map(([k, v]) => `<dt class="ds-fg-secondary">${esc(k)}</dt><dd>${v}</dd>`).join('')}</dl>`);
  }
  if (data.items.length) {
    const lines = data.items.map((item) => {
      const cell = (name: string) => (item[name] ? shown(name, { ...item[name], page: null }) : '–');
      return `<tr><td>${cell('name')}</td><td>${cell('quantity')}</td><td>${cell('amount')}</td></tr>`;
    });
    parts.push(`<table class="ds-text-callout fp-lines"><thead><tr><th scope="col">Dòng hàng</th><th scope="col">SL</th><th scope="col">Thành tiền</th></tr></thead><tbody>${lines.join('')}</tbody></table>`);
  }
  if (data.summary) {
    if (data.summary_unverified) {
      parts.push('<span class="ds-text-callout fp-danger">Tóm tắt có số liệu chưa xác minh</span>');
    }
    parts.push(`<span class="ds-text-callout ds-fg-secondary">Tóm tắt do AI viết, hãy đối chiếu bản gốc.</span>
      <p class="ds-text-body fp-summary">${esc(data.summary)}</p>
      ${data.summary_partial ? '<span class="ds-text-callout ds-fg-secondary">Tài liệu dài: tóm tắt chỉ gồm phần đầu.</span>' : ''}`);
  }
  const have = new Set(host.tags());
  const offered = data.suggested_tags.filter((tag) => !have.has(tag));
  if (offered.length) {
    const chips = offered.map((tag) =>
      host.canEdit()
        ? `<button type="button" class="ds-chip" data-insight-tag="${esc(tag)}" aria-label="Thêm nhãn ${esc(tag)}">+ ${esc(tag)}</button>`
        : `<span class="ds-chip">${esc(tag)}</span>`,
    );
    parts.push(`<span class="ds-text-callout ds-fg-secondary">Nhãn gợi ý</span><div class="ds-cluster fp-chips">${chips.join('')}</div>`);
  }
  const quick: [string, string][] = [];
  for (const [name, label] of QUICK) {
    const found = data.quick?.[name] ?? [];
    if (found.length) quick.push([label, [...new Set(found.map((entry) => entry.text))].slice(0, 8).map(esc).join('<br>')]);
  }
  if (quick.length) {
    parts.push(`<dl class="ds-text-callout fp-facts">${quick.map(([k, v]) => `<dt class="ds-fg-secondary">${k}</dt><dd>${v}</dd>`).join('')}</dl>`);
  }
  return parts.join('');
}

export function createInsights(host: InsightsHost) {
  const el = document.createElement('div');
  el.className = 'fp-section fp-insights';
  let state: InsightState | Error | null = null;
  let sending = false;
  let dead = false;
  let timer = 0;
  let seq = 0;
  let analyzedAt: string | null | undefined; // undefined until the first answer
  let pending: AbortController | null = null; // the request under way

  const running = () => !(state instanceof Error) && (state?.job?.status === 'queued' || state?.job?.status === 'running');

  const button = (label: string) =>
    host.canEdit() && host.isCurrent() && !(state instanceof Error) && state?.available
      ? `<button type="button" class="ds-btn ds-btn--secondary ds-btn--sm" data-insight-analyze ${sending ? 'disabled' : ''}>${label}</button>`
      : '';

  function body(): string {
    if (state === null) return skeleton(2);
    if (state instanceof Error) {
      return `<p class="ds-text-callout fp-danger" role="alert">Không tải được phân tích: ${esc(state.message)}</p>`;
    }
    const data = state.insights;
    const stale = state.outdated
      ? '<p class="ds-text-callout fp-danger" role="status">Kết quả cũ: tệp đã được xử lý lại sau lần phân tích này.</p>'
      : '';
    const content = data ? stale + record(data, host) : '';
    if (running()) return `<p class="ds-text-callout ds-fg-secondary" role="status">Đang phân tích…</p>${content}`;
    if (state.job?.status === 'failed') {
      const reason = String(state.job.error ?? '').replace(/^\w+(Error|Exception|Conflict): /, '') || 'lỗi không xác định';
      return `<p class="ds-text-callout fp-danger" role="alert">Phân tích thất bại: ${esc(reason)}</p>${button('Thử lại')}${content}`;
    }
    if (!data?.analyzed_at && !content) {
      return `<p class="ds-text-callout ds-fg-secondary">Chưa phân tích.</p>${button('Phân tích')}`;
    }
    return `${content}${button(data?.analyzed_at ? 'Phân tích lại' : 'Phân tích')}`;
  }

  function draw() {
    // Without the feature and without an earlier result there is nothing to say.
    const empty = state !== null && !(state instanceof Error) && !state.available && !state.insights;
    el.hidden = empty;
    el.innerHTML = empty ? '' : `<h3 class="ml-section-label">Phân tích</h3>${body()}`;
  }

  async function load() {
    const request = ++seq;
    window.clearTimeout(timer);
    pending?.abort();
    pending = new AbortController();
    let next: InsightState | Error;
    try {
      next = await driveApi.insights(host.fileId, host.version(), pending.signal);
    } catch (err) {
      next = err as Error;
    }
    if (dead || request !== seq) return;
    state = next;
    draw();
    if (!(next instanceof Error)) {
      const at = next.insights?.analyzed_at ?? null;
      if (analyzedAt !== undefined && at !== analyzedAt) host.analyzed?.();
      analyzedAt = at;
    }
    if (running()) timer = window.setTimeout(load, POLL_MS);
  }

  el.addEventListener('click', async (ev) => {
    const target = ev.target as Element;
    const tag = target.closest<HTMLElement>('[data-insight-tag]');
    if (tag) {
      (tag as HTMLButtonElement).disabled = true;
      await host.addTag(tag.dataset.insightTag!).catch((err: Error) => toast(`Không thêm được nhãn: ${err.message}`, 'err'));
      if (!dead) draw();
      return;
    }
    if (!target.closest('[data-insight-analyze]') || sending) return;
    sending = true;
    draw();
    try {
      await driveApi.analyze(host.fileId);
      sending = false;
      await load();
    } catch (err) {
      sending = false;
      if (dead) return;
      toast(err instanceof ApiError && err.status === 403 ? 'Bạn không có quyền phân tích tệp này.' : (err as Error).message, 'err');
      draw();
    }
  });

  draw(); // the screen loads it, once the settings are known
  return {
    el,
    /** The file changed: its tags, its processing or its version. */
    reload: load,
    destroy() {
      dead = true;
      window.clearTimeout(timer);
      pending?.abort();
    },
  };
}
