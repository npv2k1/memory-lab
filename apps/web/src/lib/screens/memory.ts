/** Ký ức: write a memory, read the timeline of one bank, filter it, delete from it. */
import { ApiError, apiFetch, jsonBody, onIdentityChange } from '../core/api';
import { $, $input, $select, delegate, esc } from '../core/dom';
import { splitTags } from '../core/format';
import { currentRoute, links, navigate, type Route } from '../core/router';
import { restoreScroll } from '../core/scroll';
import { getSpace, isDevMode, refreshSummary } from '../core/store';
import { confirmDialog, promptDialog } from '../ui/dialog';
import { icon } from '../ui/icons';
import { openMenu } from '../ui/menu';
import { emptyState, errorState, skeleton } from '../ui/states';
import { toast } from '../ui/toast';
import { memoryHref, type MemoryRecord } from './askData';
import { shorten } from './askText';
import { canEdit, DEFAULT_BANK, loadBanks, openBankMenu, type Banks } from './memoryBanks';
import { entityKey, markClipped, timelineHtml } from './memoryView';

const LIMIT = 500; // the most /memory/records returns

type FilterKey = 'session' | 'tag' | 'entity';
type Option = { value: string; label: string };
const FILTERS: { key: FilterKey; title: string; options: (records: MemoryRecord[]) => [string, string][] }[] = [
  { key: 'session', title: 'Phiên', options: (rs) => rs.map((r) => [r.session_id, r.session_id]) },
  { key: 'tag', title: 'Nhãn', options: (rs) => rs.flatMap((r) => r.tags.map((t): [string, string] => [t, t])) },
  { key: 'entity', title: 'Thực thể', options: (rs) => rs.flatMap((r) => r.entities.map((e): [string, string] => [entityKey(e), e.name])) },
];

let seq = 0; // a newer load makes older answers stale
let bankId = DEFAULT_BANK;
let banks: Banks | null = null;
let records: MemoryRecord[] = [];
let shown = ''; // bank of `records`; '' after the identity changed
let loadError: Error | null = null;
const active: Record<FilterKey, Option | null> = { session: null, tag: null, entity: null };
const expanded = new Set<string>();

// ---------- Rendering ----------
function matches(record: MemoryRecord, needle: string): boolean {
  if (active.session && record.session_id !== active.session.value) return false;
  if (active.tag && !record.tags.includes(active.tag.value)) return false;
  if (active.entity && !record.entities.some((e) => entityKey(e) === active.entity!.value)) return false;
  if (!needle) return true;
  const text = `${record.content} ${record.session_id} ${record.tags.join(' ')} ${record.entities.map((e) => e.name).join(' ')}`;
  return text.toLowerCase().includes(needle);
}

/** Not signed in or not allowed: nothing of the bank may be shown or changed. */
const denied = () => loadError instanceof ApiError && (loadError.status === 401 || loadError.status === 403);

const hasFilter = () => Boolean($input('mem-filter-q').value.trim() || active.session || active.tag || active.entity);

function renderTimeline(): void {
  const wrap = $('memory-timeline');
  $('btn-clear-mem-filters').hidden = !hasFilter();
  if (loadError) {
    wrap.innerHTML = errorState('Không thể tải ký ức', loadError, { retry: true });
    return;
  }
  const found = records.filter((r) => matches(r, $input('mem-filter-q').value.trim().toLowerCase()));
  if (!found.length) {
    wrap.innerHTML = hasFilter()
      ? emptyState({ title: 'Không có ký ức nào khớp bộ lọc', description: 'Thử bỏ bớt bộ lọc để xem lại toàn bộ dòng thời gian.', iconName: 'searchOff' })
      : emptyState({
          title: 'Chưa có ký ức nào được lưu',
          description: canEdit(banks, bankId) ? 'Gõ một ghi chú vào ô phía trên để bắt đầu.' : `Bank ${bankId} chưa có ký ức.`,
          iconName: 'clock',
        });
    return;
  }
  const truncated = records.length === LIMIT ? `<p class="ds-text-callout ds-fg-secondary">Chỉ hiện ${LIMIT} ký ức mới nhất.</p>` : '';
  wrap.innerHTML = timelineHtml(found, expanded) + truncated;
  markClipped(wrap);
}

function renderPills(): void {
  const chevron = icon('chevronDown', { size: 10 });
  $('mem-filter-pills').innerHTML = FILTERS.map(({ key, title }) => {
    const chosen = active[key];
    if (!chosen) {
      return `<button type="button" class="ml-pill-btn" id="mem-filter-${key}" data-filter="${key}" aria-haspopup="menu">${title} ${chevron}</button>`;
    }
    const text = `${title}: ${chosen.label}`;
    return `<button type="button" class="ml-pill-btn" id="mem-filter-${key}" data-filter="${key}" aria-pressed="true" aria-label="Bỏ lọc ${esc(text)}" title="${esc(text)}">
      <span class="ds-truncate mem-pill__text">${esc(`${title}: ${shorten(chosen.label, 30)}`)}</span> ${icon('close', { size: 10 })}
    </button>`;
  }).join('');
}

/** What the composer and the header say about the current bank and choices. */
function renderChrome(): void {
  const editable = canEdit(banks, bankId);
  $('memory-form').hidden = denied() || (banks !== null && !editable);
  $('mem-readonly').hidden = denied() || banks === null || editable;
  $<HTMLButtonElement>('mem-bank').disabled = banks === null;
  $('mem-bank-label').textContent = `Bank: ${shorten(bankId, 24)}`;
  $('mem-bank').title = `Bank: ${bankId}`;
  const session = $input('mem-opt-session').value.trim() || 'default';
  $('mem-session-label').textContent = `Phiên: ${shorten(session, 24)}`;
  const tags = splitTags($input('mem-opt-tags').value);
  $('mem-tags-label').textContent = tags.length ? `Nhãn: ${shorten(tags.join(', '), 24)}` : '+ Nhãn';
}

// ---------- Loading ----------
/** False when a newer load took over. */
async function load(): Promise<boolean> {
  const current = ++seq;
  if (bankId !== shown) {
    shown = bankId;
    records = [];
    banks = null;
    loadError = null;
    expanded.clear();
    $('memory-timeline').innerHTML = skeleton(3);
    renderChrome();
  }
  try {
    const loadedBanks = await loadBanks();
    // A bank that holds no memory yet would answer 404.
    const list = loadedBanks.memory.includes(bankId)
      ? await apiFetch<MemoryRecord[]>(`/memory/records?limit=${LIMIT}&bank_id=${encodeURIComponent(bankId)}`)
      : [];
    if (current !== seq) return false;
    banks = loadedBanks;
    records = list;
    loadError = null;
  } catch (err) {
    if (current !== seq) return false;
    loadError = err as Error;
    if (denied()) {
      records = [];
      banks = null;
    }
  }
  renderChrome();
  renderTimeline();
  return true;
}

function forgetData(): void {
  seq++;
  shown = '';
  records = [];
  banks = null;
  loadError = null;
  expanded.clear();
  for (const key of Object.keys(active) as FilterKey[]) active[key] = null;
  $('memory-timeline').textContent = '';
  // Changed from another tab while this screen is open: load it again.
  if (!$('screen-memory').hidden) show(currentRoute());
}

function selectBank(id: string): void {
  for (const key of Object.keys(active) as FilterKey[]) active[key] = null;
  $input('mem-filter-q').value = '';
  navigate(memoryHref(id), { replace: true });
  $('mem-bank').focus();
}

// ---------- Actions ----------
let saving = false;

async function save(): Promise<void> {
  const input = $<HTMLTextAreaElement>('memory-input');
  const content = input.value.trim();
  if (!content || saving) return input.focus();
  saving = true;
  const button = $<HTMLButtonElement>('btn-save-memory');
  button.disabled = true;
  try {
    await apiFetch(
      '/memory/store',
      jsonBody('POST', {
        content,
        bank_id: bankId,
        session_id: $input('mem-opt-session').value.trim() || 'default',
        role: $select('mem-opt-role').value,
        strategy: isDevMode() ? $select('mem-opt-strategy').value : 'hybrid',
        tags: splitTags($input('mem-opt-tags').value),
      }),
    );
    input.value = '';
    toast('Đã lưu ký ức mới', 'ok');
    refreshSummary();
    await load();
  } catch (err) {
    toast(`Không thể lưu ký ức: ${(err as Error).message}`, 'err'); // the text stays in the box
  } finally {
    saving = false;
    button.disabled = false;
  }
}

async function remove(record: MemoryRecord): Promise<void> {
  const bank = bankId;
  const preview = record.content.length > 120 ? `${record.content.slice(0, 118)}…` : record.content;
  const ok = await confirmDialog({
    title: 'Xoá ký ức này?',
    message: `“${preview}” sẽ bị xoá khỏi bank ${bank}. Không thể hoàn tác.`,
    confirmLabel: 'Xoá ký ức',
    destructive: true,
  });
  if (!ok) return;
  try {
    await apiFetch(`/memory/records/${encodeURIComponent(record.id)}?bank_id=${encodeURIComponent(bank)}`, { method: 'DELETE' });
    toast('Đã xoá ký ức', 'ok');
    refreshSummary();
    await load();
  } catch (err) {
    toast(`Không thể xoá: ${(err as Error).message}`, 'err');
  }
}

async function copy(text: string): Promise<void> {
  try {
    await navigator.clipboard.writeText(text);
    toast('Đã chép nội dung', 'ok');
  } catch {
    toast('Trình duyệt không cho chép vào bộ nhớ tạm', 'err');
  }
}

function openRowMenu(button: HTMLElement): void {
  const record = records.find((r) => r.id === button.closest<HTMLElement>('.memory-card')!.dataset.id);
  if (!record) return;
  openMenu(button, [
    { label: 'Sao chép nội dung', onSelect: () => copy(record.content) },
    {
      label: 'Chỉ xem phiên này',
      onSelect: () => setFilter('session', { value: record.session_id, label: record.session_id }),
    },
    ...(canEdit(banks, bankId)
      ? ['divider' as const, { label: 'Xoá ký ức…', destructive: true, onSelect: () => remove(record) }]
      : []),
  ]);
}

function setFilter(key: FilterKey, option: Option | null): void {
  active[key] = option;
  renderPills();
  renderTimeline();
  $(`mem-filter-${key}`).focus();
}

function onFilterClick(button: HTMLElement): void {
  const filter = FILTERS.find((f) => f.key === button.dataset.filter)!;
  if (active[filter.key]) return setFilter(filter.key, null);
  const options = Array.from(new Map(filter.options(records)), ([value, label]) => ({ value, label })).sort((a, b) =>
    a.label.localeCompare(b.label, 'vi'),
  );
  openMenu(
    button,
    options.length
      ? options.map((o) => ({ label: shorten(o.label), onSelect: () => setFilter(filter.key, o) }))
      : [{ label: `Chưa có ${filter.title.toLowerCase()} nào`, disabled: true }],
  );
}

// ---------- Composer ----------
function setOptions(open: boolean): void {
  $('memory-options-panel').hidden = !open;
  $('btn-toggle-mem-opts').setAttribute('aria-expanded', String(open));
}

function setSession(value: string): void {
  $input('mem-opt-session').value = value;
  renderChrome();
}

function openSessionMenu(): void {
  const sessions = Array.from(new Set(['default', ...records.map((r) => r.session_id)])).sort();
  openMenu($('mem-session'), [
    ...sessions.map((s) => ({ label: shorten(s), onSelect: () => setSession(s) })),
    'divider',
    {
      label: 'Phiên mới…',
      onSelect: async () => {
        const name = await promptDialog({ title: 'Phiên mới', label: 'Tên phiên', confirmLabel: 'Dùng phiên này' });
        if (name) setSession(name);
      },
    },
  ]);
}

export function init() {
  onIdentityChange(forgetData);
  $('memory-form').addEventListener('submit', (ev) => {
    ev.preventDefault();
    save();
  });
  $('memory-input').addEventListener('keydown', (ev) => {
    if (ev.key !== 'Enter' || !(ev.metaKey || ev.ctrlKey)) return;
    ev.preventDefault();
    save();
  });
  $('btn-toggle-mem-opts').addEventListener('click', () => {
    const open = $('memory-options-panel').hidden;
    setOptions(open);
    if (open) $input('mem-opt-tags').focus();
  });
  $('mem-session').addEventListener('click', openSessionMenu);
  for (const id of ['mem-opt-session', 'mem-opt-tags']) $(id).addEventListener('input', renderChrome);
  $('mem-bank').addEventListener('click', () => {
    if (banks) openBankMenu(banks, bankId, selectBank);
  });

  $('mem-filter-q').addEventListener('input', renderTimeline);
  delegate($('mem-filter-pills'), 'click', '[data-filter]', onFilterClick);
  $('btn-clear-mem-filters').addEventListener('click', () => {
    $input('mem-filter-q').value = '';
    for (const key of Object.keys(active) as FilterKey[]) active[key] = null;
    renderPills();
    renderTimeline();
    $input('mem-filter-q').focus();
  });

  const timeline = $('memory-timeline');
  delegate(timeline, 'click', '[data-retry]', () => {
    loadError = null;
    timeline.innerHTML = skeleton(3);
    load();
  });
  delegate(timeline, 'click', '[data-jump-entity]', (button) => navigate(links.explore('do-thi', button.dataset.jumpEntity)));
  delegate(timeline, 'click', '[data-menu]', openRowMenu);
  delegate(timeline, 'click', '[data-more]', (button) => {
    const row = button.closest<HTMLElement>('.memory-card')!;
    const open = row.classList.toggle('is-expanded');
    button.setAttribute('aria-expanded', String(open));
    button.textContent = open ? 'Thu gọn' : 'Xem đầy đủ';
    if (open) expanded.add(row.dataset.id!);
    else expanded.delete(row.dataset.id!);
  });
}

export function show(route: Route) {
  const next = route.query.get('bank') || getSpace() || DEFAULT_BANK;
  if (next !== bankId) {
    for (const key of Object.keys(active) as FilterKey[]) active[key] = null;
    bankId = next;
  }
  $('mem-opt-strategy-wrap').hidden = !isDevMode();
  renderChrome();
  renderPills();
  load().then((current) => current && restoreScroll());
}

export function hide() {
  seq++;
}
