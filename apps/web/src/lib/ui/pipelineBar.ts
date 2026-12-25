/** The 4-step bar: Tệp → Chỉ mục & metadata → Tri thức → Hỏi có trích dẫn, with the counts of the current space. */
import { esc } from '../core/dom';
import { formatNumber } from '../core/format';
import { links } from '../core/router';
import { getSummary, getSummaryError, refreshSummary, subscribe } from '../core/store';

export type PipelineStep = 'tep' | 'chiMuc' | 'triThuc' | 'hoi';

const count = (value: number | undefined) => (value === undefined ? '…' : formatNumber(value));

/** Render into `container` and keep the counts current. Call once per container (from init). */
export function mountPipelineBar(container: HTMLElement, current: PipelineStep): void {
  const render = () => {
    const s = getSummary();
    const failed = getSummaryError() ? 'Không tải được số liệu' : '';
    const steps: { key: PipelineStep; title: string; meta: string; href: string }[] = [
      { key: 'tep', title: 'Tệp', meta: failed || `${count(s?.files)} tệp, mọi loại`, href: links.drive() },
      { key: 'chiMuc', title: 'Chỉ mục & metadata', meta: failed || `${count(s?.indexed_files)} tệp · ${count(s?.chunks)} đoạn`, href: links.index() },
      { key: 'triThuc', title: 'Tri thức', meta: failed || `${count(s?.entities)} thực thể · ${count(s?.memories)} ký ức`, href: links.explore() },
      { key: 'hoi', title: 'Hỏi có trích dẫn', meta: 'Trả lời kèm nguồn', href: links.ask() },
    ];
    container.innerHTML = `<nav class="ml-group ml-pipeline" aria-label="Luồng tri thức">${steps
      .map(
        (step, i) => `<a class="ml-pipeline__step" href="${esc(step.href)}"${step.key === current ? ' aria-current="step"' : ''}>
          <span class="ml-pipeline__dot">${i + 1}</span>
          <span class="ml-pipeline__text">
            <span class="ml-pipeline__title">${esc(step.title)}</span>
            <span class="ml-pipeline__meta">${esc(step.meta)}</span>
          </span>
        </a>`,
      )
      .join('')}</nav>`;
  };
  render();
  subscribe(render);
  refreshSummary();
}
