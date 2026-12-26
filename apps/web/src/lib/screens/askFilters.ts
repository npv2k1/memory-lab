/** Scope control and filter pills of the Hỏi screen. */
import { $, esc } from '../core/dom';
import { icon } from '../ui/icons';
import { openMenu } from '../ui/menu';
import { createSegmented } from '../ui/segmented';
import { effectiveScope, type Catalog, type Query, type Scope } from './askData';
import { shorten } from './askText';

type Key = 'month' | 'bank' | 'tag' | 'type' | 'tep';
type Option = { value: string; label: string };
type Filter = { key: Key; id: string; title: string; none: string; options: (catalog: Catalog) => Option[] };

const MIME_LABELS: Record<string, string> = {
  'application/pdf': 'PDF',
  'application/vnd.openxmlformats-officedocument.wordprocessingml.document': 'Word',
  'text/markdown': 'Markdown',
  'text/plain': 'Văn bản',
  'text/html': 'HTML',
};

const distinct = (values: string[]) => Array.from(new Set(values.filter(Boolean))).sort();
const monthLabel = (month: string) => `Tháng ${month.slice(5)}/${month.slice(0, 4)}`;

function typeLabel(mime: string, catalog: Catalog): string {
  return MIME_LABELS[mime] ?? catalog.docs.value.find((d) => d.mime_type === mime)?.extension.toUpperCase() ?? mime;
}

const FILTERS: Filter[] = [
  {
    key: 'month',
    id: 'ask-time-filter',
    title: 'Thời gian',
    none: 'Chưa có ký ức để lọc theo tháng',
    options: (c) =>
      distinct(c.memories.value.map((m) => m.timestamp.slice(0, 7)))
        .reverse()
        .map((month) => ({ value: month, label: monthLabel(month) })),
  },
  {
    key: 'bank',
    id: 'ask-bank-filter',
    title: 'Bank',
    none: 'Chưa có bank nào',
    options: (c) =>
      distinct([...c.spaces.map((s) => s.bank_id), ...c.memories.value.map((m) => m.bank_id)]).map((id) => ({ value: id, label: id })),
  },
  {
    key: 'tag',
    id: 'ask-tag-filter',
    title: 'Nhãn',
    none: 'Chưa có tệp nào gắn nhãn',
    options: (c) => distinct(c.docs.value.flatMap((d) => d.tags)).map((tag) => ({ value: tag, label: tag })),
  },
  {
    key: 'type',
    id: 'ask-type-filter',
    title: 'Loại tệp',
    none: 'Chưa có tệp nào',
    options: (c) => distinct(c.docs.value.map((d) => d.mime_type)).map((mime) => ({ value: mime, label: typeLabel(mime, c) })),
  },
  {
    key: 'tep',
    id: 'ask-doc-filter',
    title: 'Tệp',
    none: 'Chưa có tệp nào trong chỉ mục',
    options: (c) =>
      c.docs.value
        .filter((d) => d.latest_run?.status === 'completed')
        .map((d) => ({ value: d.id, label: d.filename }))
        .sort((a, b) => a.label.localeCompare(b.label, 'vi')),
  },
];

/** What a filter's current value is called; the raw value until the lists are loaded. */
export function filterLabel(key: Key, query: Query, catalog: Catalog | null): string {
  const value = query[key];
  if (key === 'month') return monthLabel(value);
  if (!catalog) return value;
  if (key === 'type') return typeLabel(value, catalog);
  if (key === 'tep') return catalog.docs.value.find((d) => d.id === value)?.filename ?? value.slice(0, 12);
  return value;
}

/** Choosing a value drops the filters that would reach nothing together with it. */
function withFilter(query: Query, key: Key, value: string): Query {
  const next = { ...query, [key]: value };
  if (!value) return next;
  if (key === 'month') return { ...next, scope: 'memory', tep: '', tag: '', type: '' };
  if (key === 'bank') return next;
  return { ...next, scope: 'documents', month: '' };
}

function pill(filter: Filter, query: Query, catalog: Catalog | null): string {
  if (!query[filter.key]) {
    return `<button type="button" class="ml-pill-btn" id="${filter.id}" data-filter="${filter.key}" aria-haspopup="menu">${esc(filter.title)} ${icon('chevronDown', { size: 10 })}</button>`;
  }
  const full = filterLabel(filter.key, query, catalog);
  const text = `${filter.title}: ${full}`;
  return `<button type="button" class="ml-pill-btn" id="${filter.id}" data-filter="${filter.key}" aria-pressed="true" aria-label="Bỏ lọc ${esc(text)}" title="${esc(text)}">
    <span class="ds-truncate ask-pill__text">${esc(`${filter.title}: ${shorten(full, 30)}`)}</span> ${icon('close', { size: 10 })}
  </button>`;
}

/** On the home page every filter has a pill; above results only the common ones, the rest sit behind "Thêm bộ lọc". */
function pillsHtml(query: Query, catalog: Catalog | null): string {
  if (!query.q) return FILTERS.map((f) => pill(f, query, catalog)).join('');
  const active = FILTERS.filter((f) => query[f.key]);
  const common = FILTERS.filter((f) => !query[f.key] && (f.key === 'month' || f.key === 'tag'));
  const more = FILTERS.length > active.length + common.length;
  return (
    [...active, ...common].map((f) => pill(f, query, catalog)).join('') +
    (more ? '<button type="button" class="ml-pill-btn" id="ask-more-filters" aria-haspopup="menu">Thêm bộ lọc</button>' : '')
  );
}

export function mountFilters(current: () => { query: Query; catalog: Catalog | null }, apply: (next: Query) => void) {
  const scope = createSegmented<Scope>({
    label: 'Phạm vi tìm kiếm',
    options: [
      { value: 'all', label: 'Tất cả' },
      { value: 'documents', label: 'Tệp' },
      { value: 'memory', label: 'Ký ức' },
    ],
    value: 'all',
    onChange: (value) => {
      const next = { ...current().query, scope: value };
      if (value !== 'documents') Object.assign(next, { tep: '', tag: '', type: '' });
      if (value !== 'memory') next.month = '';
      apply(next);
    },
  });
  for (const button of scope.el.querySelectorAll<HTMLElement>('[data-value]')) button.dataset.askScope = button.dataset.value;
  $('ask-scope').append(scope.el);

  const focus = (id: string) => (document.getElementById(id) ?? document.getElementById('ask-more-filters'))?.focus();

  const openOptions = (anchor: HTMLElement, filter: Filter) => {
    const { query, catalog } = current();
    const options = catalog ? filter.options(catalog) : [];
    const items = options.map((option) => ({
      label: shorten(option.label),
      onSelect: () => {
        apply(withFilter(query, filter.key, option.value));
        focus(filter.id);
      },
    }));
    const empty = catalog ? filter.none : 'Đang tải…';
    openMenu(anchor, items.length ? items : [{ label: empty, disabled: true }]);
  };

  $('ask-pills').addEventListener('click', (ev) => {
    const button = (ev.target as Element).closest('button');
    if (!button) return;
    const { query } = current();
    const filter = FILTERS.find((f) => f.key === button.dataset.filter);
    if (!filter) {
      const hidden = FILTERS.filter((f) => !query[f.key] && f.key !== 'month' && f.key !== 'tag');
      openMenu(
        button,
        hidden.map((f) => ({ label: `${f.title}…`, onSelect: () => openOptions(button, f) })),
      );
      return;
    }
    if (!query[filter.key]) return openOptions(button, filter);
    apply(withFilter(query, filter.key, ''));
    focus(filter.id);
  });

  return () => {
    const { query, catalog } = current();
    scope.set(effectiveScope(query));
    $('ask-pills').innerHTML = pillsHtml(query, catalog);
  };
}
