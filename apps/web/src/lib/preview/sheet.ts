/** Spreadsheets: one tab per sheet, first row and first column stay in view. */
import { esc } from '../core/dom';
import { formatNumber } from '../core/format';
import type { Host, PreviewOf, Viewer } from './types';

export function sheetViewer(host: Host, preview: PreviewOf<'sheet'>): Viewer {
  const { sheets, truncated } = preview;
  host.meta(['Bảng tính', `${sheets.length} trang tính`]);
  if (!sheets.length) {
    host.stage.innerHTML = '<div class="fp-scroll fp-center"><p class="ds-fg-secondary">Tệp không có trang tính nào.</p></div>';
    return {};
  }
  host.stage.innerHTML = `<div class="fp-sheet">
    <div class="fp-sheet__tabs" role="tablist" aria-label="Trang tính">
      ${sheets.map((s, i) => `<button type="button" role="tab" id="fp-tab-${i}" aria-controls="fp-sheet-panel" data-sheet="${i}" title="${esc(s.name)}">${esc(s.name)}</button>`).join('')}
    </div>
    <p class="fp-note" role="status" hidden></p>
    <div class="fp-scroll fp-sheet__grid" id="fp-sheet-panel" role="tabpanel" tabindex="0"></div>
  </div>`;
  // `truncated` is for the whole file: when some sheet shows why, the others are complete.
  const isPartial = (s: (typeof sheets)[number]) => s.row_count > s.rows.length || s.column_count > (s.rows[0]?.length ?? s.column_count);
  const explained = sheets.some(isPartial);
  const tabs = [...host.stage.querySelectorAll<HTMLButtonElement>('[role="tab"]')];
  const grid = host.stage.querySelector<HTMLElement>('.fp-sheet__grid')!;
  const note = host.stage.querySelector<HTMLElement>('.fp-note')!;

  function open(index: number) {
    const sheet = sheets[index];
    tabs.forEach((tab, i) => {
      tab.setAttribute('aria-selected', String(i === index));
      tab.tabIndex = i === index ? 0 : -1;
    });
    grid.setAttribute('aria-labelledby', `fp-tab-${index}`);
    const columns = Math.min(sheet.column_count, sheet.rows[0]?.length ?? 0);
    const partial = isPartial(sheet);
    note.hidden = !partial && (!truncated || explained);
    note.textContent = partial
      ? `Đang hiện ${formatNumber(sheet.rows.length)}/${formatNumber(sheet.row_count)} dòng và ${columns}/${sheet.column_count} cột. Tải xuống để xem đầy đủ.`
      : 'Bản xem trước đã được cắt bớt. Tải xuống để xem đầy đủ.';
    if (!sheet.rows.length) {
      grid.innerHTML = '<p class="fp-note">Trang tính trống.</p>';
      return;
    }
    const [head, ...body] = sheet.rows;
    grid.innerHTML = `<table class="ds-text-callout">
      <thead><tr>${head.map((c) => `<th scope="col">${esc(c)}</th>`).join('')}</tr></thead>
      <tbody>${body.map((row) => `<tr>${row.map((c, i) => (i ? `<td>${esc(c)}</td>` : `<th scope="row">${esc(c)}</th>`)).join('')}</tr>`).join('')}</tbody>
    </table>`;
    grid.scrollTo(0, 0);
  }

  tabs.forEach((tab, i) => {
    tab.addEventListener('click', () => open(i));
    tab.addEventListener('keydown', (ev) => {
      const step = ({ ArrowRight: 1, ArrowLeft: -1 } as Record<string, number>)[ev.key];
      if (!step) return;
      ev.preventDefault();
      const next = (i + step + tabs.length) % tabs.length;
      open(next);
      tabs[next].focus();
    });
  });
  open(0);
  return {};
}
