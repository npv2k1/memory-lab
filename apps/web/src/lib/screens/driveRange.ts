/** Filter of the listing by the dates and amounts read from the files (UC6). */
import type { ListingRange } from '../core/types';
import { LANGUAGES } from '../preview/insights';
import { dialogButton, openDialog } from '../ui/dialog';

const FIELDS = [
  ['date_from', 'Ngày từ', 'date'],
  ['date_to', 'Đến ngày', 'date'],
  ['amount_min', 'Số tiền từ (đồng)', 'number'],
  ['amount_max', 'Đến số tiền (đồng)', 'number'],
] as const;

export function rangeLabel(range: ListingRange): string {
  const parts = [
    (range.date_from ?? range.date_to) !== undefined ? 'ngày' : '',
    (range.amount_min ?? range.amount_max) !== undefined ? 'số tiền' : '',
    range.language ? 'ngôn ngữ' : '',
  ].filter(Boolean);
  return parts.length ? `Đang lọc theo ${parts.join(', ')}` : 'Ngày, số tiền, ngôn ngữ';
}

/** The new range ({} removes the filter), or null when dismissed. */
export async function rangeDialog(current: ListingRange): Promise<ListingRange | null> {
  const form = document.createElement('form');
  form.id = 'drive-range-form';
  form.className = 'ds-field';
  form.innerHTML = FIELDS.map(
    ([name, label, type]) => `<label class="ds-field__label" for="drive-range-${name}">${label}</label>
      <input id="drive-range-${name}" name="${name}" class="ds-input" type="${type}" ${type === 'number' ? 'min="0" step="1" inputmode="numeric"' : ''} />`,
  ).join('');
  form.insertAdjacentHTML(
    'beforeend',
    `<label class="ds-field__label" for="drive-range-language">Ngôn ngữ</label>
      <select id="drive-range-language" name="language" class="ds-select"><option value="">Mọi ngôn ngữ</option>${Object.entries(LANGUAGES)
        .map(([code, name]) => `<option value="${code}">${name}</option>`)
        .join('')}</select>`,
  );
  form.querySelector<HTMLSelectElement>('[name="language"]')!.value = current.language ?? '';
  for (const [name] of FIELDS) form.querySelector<HTMLInputElement>(`[name="${name}"]`)!.value = String(current[name] ?? '');

  let result: ListingRange | null = null;
  const done = (range: ListingRange) => {
    result = range;
    dialog.close('ok');
  };
  form.addEventListener('submit', (ev) => {
    ev.preventDefault();
    const filled = [...new FormData(form)].filter(([, value]) => value !== '');
    done(Object.fromEntries(filled.map(([name, value]) => [name, name.startsWith('amount') ? Number(value) : value])));
  });
  const dialog = openDialog({
    title: 'Lọc theo ngày, số tiền, ngôn ngữ',
    subtitle: 'Dựa trên ngày, số tiền và ngôn ngữ đọc được trong tệp đã phân tích.',
    body: form,
    footer: [
      dialogButton('Bỏ lọc', { variant: 'ghost', onClick: () => done({}) }),
      dialogButton('Áp dụng', { variant: 'primary', type: 'submit', form: form.id }),
    ],
  });
  await dialog.closed;
  return result;
}
