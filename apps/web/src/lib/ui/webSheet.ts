/** "Thêm trang web" sheet: a new web source, or the crawl options of an existing one. */
import { apiFetch, jsonBody } from '../core/api';
import { esc, setSelectValue } from '../core/dom';
import { splitTags } from '../core/format';
import { dialogButton, openDialog } from './dialog';
import { toast } from './toast';

export type WebSourceRecord = {
  id: string;
  root_url: string;
  bank_id: string;
  status: 'queued' | 'crawling' | 'ready' | 'failed';
  error: string | null;
  max_depth: number;
  max_pages: number;
  refresh_interval_hours: number | null;
  tags: string[];
  page_count: number;
  last_crawled_at: string | null;
  next_crawl_at: string | null;
};

const CHEVRON =
  '<svg class="ds-select-wrap__chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" aria-hidden="true"><polyline points="6 9 12 15 18 9"/></svg>';

const FIELDS = `
  <div class="ds-field">
    <label class="ds-field__label" for="web-url">Địa chỉ trang web</label>
    <input id="web-url" class="ds-input" type="url" required maxlength="2048" placeholder="https://example.com/docs" autocomplete="off" />
  </div>
  <div class="ml-group idx-web__options">
    <div class="ml-row">
      <label for="web-depth">Đi theo liên kết cùng trang</label>
      <div class="ds-select-wrap">
        <select id="web-depth" class="ds-select">
          <option value="0">Chỉ trang này</option>
          <option value="1">Sâu 1 cấp</option>
          <option value="2">Sâu 2 cấp</option>
          <option value="3">Sâu 3 cấp</option>
        </select>${CHEVRON}
      </div>
    </div>
    <div class="ml-row">
      <label for="web-max-pages">Số trang tối đa</label>
      <input id="web-max-pages" class="ds-input" type="number" min="1" max="200" value="20" required />
    </div>
    <div class="ml-row">
      <label for="web-interval">Tự cập nhật</label>
      <div class="ds-select-wrap">
        <select id="web-interval" class="ds-select">
          <option value="">Chỉ khi bấm</option>
          <option value="1">Mỗi giờ</option>
          <option value="24">Hằng ngày</option>
          <option value="168">Hằng tuần</option>
        </select>${CHEVRON}
      </div>
    </div>
  </div>
  <div class="idx-web__pair">
    <div class="ds-field">
      <label class="ds-field__label" for="web-bank">Bank</label>
      <input id="web-bank" class="ds-input" placeholder="default" autocomplete="off" list="web-banks" />
      <datalist id="web-banks"></datalist>
    </div>
    <div class="ds-field">
      <label class="ds-field__label" for="web-tags">Nhãn</label>
      <input id="web-tags" class="ds-input" placeholder="hướng dẫn, api" autocomplete="off" />
      <span class="ds-field__helper">Cách nhau bằng dấu phẩy</span>
    </div>
  </div>
  <p class="idx-web__error" role="alert" hidden></p>`;

export function openWebSheet({
  source,
  bank = '',
  banks,
  onSaved,
}: {
  source?: WebSourceRecord; // given: change its options; the address and bank stay
  bank?: string;
  banks: string[];
  onSaved: () => void;
}): void {
  const form = document.createElement('form');
  form.id = 'web-source-form';
  form.className = 'idx-web';
  form.innerHTML = FIELDS;
  const field = (id: string) => form.querySelector<HTMLInputElement>(`#${id}`)!;
  const interval = form.querySelector<HTMLSelectElement>('#web-interval')!;
  form.querySelector('#web-banks')!.innerHTML = banks.map((b) => `<option value="${esc(b)}"></option>`).join('');
  field('web-bank').value = source?.bank_id ?? bank;

  if (source) {
    field('web-url').value = source.root_url;
    field('web-url').disabled = true;
    field('web-bank').disabled = true;
    field('web-depth').value = String(source.max_depth);
    field('web-max-pages').value = String(source.max_pages);
    const hours = String(source.refresh_interval_hours ?? '');
    setSelectValue(interval, hours);
    if (interval.selectedOptions[0].text === hours && hours) interval.selectedOptions[0].text = `Mỗi ${hours} giờ`;
    field('web-tags').value = source.tags.join(', ');
  }

  const submit = dialogButton(source ? 'Lưu' : 'Nạp trang', { variant: 'primary', type: 'submit', form: form.id });
  const dialog = openDialog({
    id: 'web-sheet',
    title: source ? 'Sửa nguồn web' : 'Thêm trang web',
    subtitle: source
      ? 'Tuỳ chọn mới áp dụng từ lần cập nhật sau.'
      : 'Mỗi trang lấy về thành một tài liệu riêng, được chia đoạn và lập chỉ mục như tệp tải lên.',
    body: form,
    footer: [dialogButton('Huỷ', { onClick: () => dialog.close() }), submit],
  });
  (source ? field('web-depth') : field('web-url')).focus();

  form.addEventListener('submit', async (ev) => {
    ev.preventDefault();
    const failure = form.querySelector<HTMLElement>('.idx-web__error')!;
    failure.hidden = true;
    submit.disabled = true;
    const options = {
      max_depth: Number(field('web-depth').value),
      max_pages: Number(field('web-max-pages').value),
      refresh_interval_hours: interval.value ? Number(interval.value) : null,
      tags: splitTags(field('web-tags').value),
    };
    try {
      if (source) await apiFetch(`/sources/${encodeURIComponent(source.id)}`, jsonBody('PATCH', options));
      else {
        const body = { ...options, url: field('web-url').value.trim(), bank_id: field('web-bank').value.trim() || null };
        await apiFetch('/sources/web', jsonBody('POST', body));
      }
      dialog.close('ok');
      toast(source ? 'Đã lưu tuỳ chọn nguồn web' : 'Đang nạp trang web trong nền…', 'ok');
      onSaved();
    } catch (err) {
      submit.disabled = false;
      failure.textContent = `${source ? 'Không lưu được' : 'Không thể nạp trang'}: ${(err as Error).message}`;
      failure.hidden = false;
    }
  });
}
