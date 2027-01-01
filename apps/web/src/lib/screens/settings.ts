import { ApiError, apiFetch, getConnection, jsonBody, onIdentityChange, setConnection } from '../core/api';
import { $, $input, $select, esc } from '../core/dom';
import { formatBytes, formatDateTime, formatNumber } from '../core/format';
import type { Route } from '../core/router';
import { restoreScroll } from '../core/scroll';
import { isDevMode, refreshSummary, setDevMode } from '../core/store';
import { getTheme, setTheme, type Theme } from '../core/theme';
import { driveApi, type DriveSettings, type Space } from '../core/types';
import { DEFAULT_SIZES } from '../reprocess';
import { checkHealth } from '../shell';
import { createSegmented } from '../ui/segmented';
import { confirmDialog } from '../ui/dialog';
import { openFaceSheet } from '../ui/faceSheet';
import { errorState, skeleton } from '../ui/states';
import { createSwitch } from '../ui/switch';
import { toast } from '../ui/toast';

const EMB_PRESETS: Record<string, { provider: string; base_url: string; model: string }> = {
  ollama: { provider: 'ollama', base_url: 'http://ollama:11434/v1', model: 'nomic-embed-text' },
  openai: { provider: 'openai', base_url: 'https://api.openai.com/v1', model: 'text-embedding-3-small' },
  lmstudio: { provider: 'lmstudio', base_url: 'http://host.docker.internal:1234/v1', model: 'text-embedding-nomic-embed-text-v1.5' },
  openrouter: { provider: 'openrouter', base_url: 'https://openrouter.ai/api/v1', model: 'openai/text-embedding-3-small' },
};
const ROLES: Record<string, string> = { admin: 'Quản trị', editor: 'Biên tập', viewer: 'Chỉ xem' };
const SOURCES: Record<string, { label: string; tone: string }> = {
  upload: { label: 'Tải lên', tone: 'var(--keyColor)' },
  web: { label: 'Từ web', tone: 'var(--systemOrange)' },
};

let seq = 0; // bumped on every reload and on leaving: late answers are dropped
let canEdit = true;
let showFaces = false;
let busy = false;
let unit: ReturnType<typeof createSegmented<string>>;
let theme: ReturnType<typeof createSegmented<Theme>>;
let featureKeys: Record<string, boolean> = {};
let savedFeatures: Record<string, unknown> | null = null;
let overridden = false;

/** A wrong API address answers with a web page: say so instead of printing its HTML. */
function messageOf(err: unknown): string {
  const status = err instanceof ApiError ? err.status : 0;
  if (status === 401) return 'Máy chủ yêu cầu khoá API, hãy nhập ở mục Kết nối API';
  if (status === 403) return 'Tài khoản hiện tại không được phép làm việc này';
  const message = (err as Error).message;
  return message.trimStart().startsWith('<') ? 'Địa chỉ này trả về trang HTML, không phải API' : message;
}

function onRetry(box: HTMLElement, retry: () => void) {
  box.querySelector('[data-retry]')?.addEventListener('click', retry);
}

function showError(box: HTMLElement, title: string, err: unknown, retry: () => void) {
  box.innerHTML = `<div class="ml-group">${errorState(title, messageOf(err), { retry: true })}</div>`;
  onRetry(box, retry);
}

/* ---------- Features (search, memory, indexing) ---------- */

const featureFields = () => Array.from(document.querySelectorAll<HTMLElement>('#feat-form [data-feature]'));

function readFeatureField(el: HTMLElement): unknown {
  if (el.getAttribute('role') === 'switch') return el.getAttribute('aria-checked') === 'true';
  if (el === unit.el) return unit.value;
  const field = el as HTMLInputElement | HTMLSelectElement;
  if (field.type === 'number') return field.value === '' ? null : Number(field.value);
  return field.value;
}

function writeFeatureField(el: HTMLElement, value: any) {
  if (el.getAttribute('role') === 'switch') el.setAttribute('aria-checked', String(Boolean(value)));
  else if (el === unit.el) unit.set(value);
  else (el as HTMLInputElement).value = value ?? '';
}

function changedFeatures(): Record<string, unknown> {
  if (!savedFeatures) return {};
  return Object.fromEntries(
    featureFields()
      .map((el) => [el.dataset.feature!, readFeatureField(el)] as const)
      .filter(([name, value]) => value !== savedFeatures![name]),
  );
}

function updateSaveBar() {
  const count = Object.keys(changedFeatures()).length;
  $('feat-count').textContent = count ? `${count} thay đổi chưa lưu` : 'Chưa có thay đổi';
  $('feat-count').parentElement!.classList.toggle('is-dirty', count > 0);
  $<HTMLButtonElement>('btn-feat-save').disabled = !canEdit || !count || busy;
  $<HTMLButtonElement>('btn-feat-reset').disabled = !canEdit || !overridden || busy;
}

function updateFeatureKeyWarning() {
  const missing = [
    $select('feat-reranker').value === 'cross_encoder' && !featureKeys.cross_encoder && 'Model rerank sẽ được thay bằng rerank nội bộ',
    $select('feat-classifier').value === 'decisions' && !featureKeys.decisions && 'Decisions API sẽ dùng luật từ khoá',
  ].filter(Boolean);
  $('feat-key-warning').hidden = !missing.length;
  $('feat-key-warning').textContent = missing.length ? `⚠ Máy chủ chưa có OG_API_KEY: ${missing.join('; ')}.` : '';

  const graph = $select('feat-graph').value;
  const needs =
    graph === 'decisions' && !featureKeys.decisions ? 'OG_API_KEY'
    : graph === 'llm' && !featureKeys.graph_llm ? 'GRAPH_LLM_MODEL và OG_API_KEY (hoặc GRAPH_LLM_API_KEY)'
    : '';
  $('feat-graph-warning').hidden = !needs;
  $('feat-graph-warning').textContent = needs ? `⚠ Máy chủ chưa có ${needs}: đồ thị sẽ chỉ được trích bằng luật.` : '';
}

function showFeatureSettings(data: any) {
  featureKeys = data.provider_keys;
  savedFeatures = data.settings;
  overridden = data.overridden.length > 0;
  featureFields().forEach((el) => writeFeatureField(el, data.settings[el.dataset.feature!]));
  labelAppleParser();
  $('feat-summary').textContent = overridden
    ? `Đã lưu lúc ${formatDateTime(data.updated_at)}, ghi đè mặc định trong .env của máy chủ.`
    : 'Đang dùng mặc định trong .env của máy chủ. Thay đổi ở đây ghi đè mặc định đó.';
  $('feat-state').replaceChildren();
  $('feat-form').hidden = false;
  updateFeatureKeyWarning();
  updateSaveBar();
}

async function loadFeatureSettings() {
  const mine = seq;
  savedFeatures = null;
  overridden = false;
  $('feat-form').hidden = true;
  $('feat-summary').textContent = 'Đang tải…';
  $('feat-state').innerHTML = `<div class="ml-group">${skeleton(5)}</div>`;
  updateSaveBar();
  try {
    const data = await apiFetch('/settings/features');
    if (mine === seq) showFeatureSettings(data);
  } catch (err) {
    if (mine !== seq) return;
    $('feat-summary').textContent = 'Chưa đọc được cài đặt của máy chủ.';
    showError($('feat-state'), 'Không đọc được cài đặt', err, loadFeatureSettings);
  }
}

/** Run one write of the feature settings with the save bar locked. */
async function writeFeatures(request: () => Promise<any>, done: string, failed: string) {
  busy = true;
  updateSaveBar();
  try {
    showFeatureSettings(await request());
    refreshSummary();
    toast(done, 'ok');
  } catch (err) {
    toast(`${failed}: ${messageOf(err)}`, 'err');
  }
  busy = false;
  updateSaveBar();
}

/* ---------- Embedding ---------- */

const embeddingBody = () => ({
  provider: $select('emb-provider').value,
  base_url: $input('emb-base-url').value.trim(),
  model: $input('emb-model').value.trim(),
  api_key: $input('emb-api-key').value.trim() || null,
});

function markPreset() {
  const provider = $select('emb-provider').value;
  document.querySelectorAll<HTMLButtonElement>('[data-emb-preset]').forEach((btn) => {
    btn.setAttribute('aria-pressed', String(btn.dataset.embPreset === provider));
  });
}

async function loadEmbeddingSettings() {
  const mine = seq;
  if ($('emb-settings-form').hidden) $('emb-state').innerHTML = `<div class="ml-group">${skeleton(3)}</div>`;
  try {
    const data = await apiFetch('/settings/embedding');
    if (mine !== seq) return;
    const cfg = data.active || data;
    $select('emb-provider').value = cfg.provider || 'custom';
    $input('emb-base-url').value = cfg.base_url || '';
    $input('emb-model').value = cfg.model || '';
    // The stored key never comes back into the page.
    $input('emb-api-key').value = '';
    $input('emb-api-key').placeholder = cfg.has_api_key ? 'Đã có khoá' : 'sk-...';
    // Settings saved here override EMBEDDING_* in .env until the saved file is removed.
    const source = cfg.source === 'persisted'
      ? `đã lưu từ UI${cfg.updated_at ? ` lúc ${formatDateTime(cfg.updated_at)}` : ''}, ghi đè EMBEDDING_* trong .env`
      : 'từ .env (EMBEDDING_*)';
    $('emb-active-summary').textContent = `Đang dùng: ${cfg.model} (${cfg.provider || 'custom'} · ${cfg.base_url}) · Nguồn: ${source}`;
    markPreset();
    $('emb-state').replaceChildren();
    $('emb-settings-form').hidden = false;
  } catch (err) {
    if (mine !== seq) return;
    $('emb-settings-form').hidden = true;
    showError($('emb-state'), 'Không đọc được cấu hình embedding', err, loadEmbeddingSettings);
  }
}

async function testEmbedding() {
  const result = $('emb-test-result');
  const button = $<HTMLButtonElement>('btn-emb-test');
  result.textContent = 'Đang kiểm tra…';
  button.disabled = true;
  try {
    const data = await apiFetch('/settings/embedding/test', jsonBody('POST', embeddingBody()));
    result.textContent = data.ok ? `✓ Kết nối thành công (chiều vector: ${data.dimension}, ${Math.round(data.latency_ms)} ms)` : `⚠ ${data.error}`;
  } catch (err) {
    result.textContent = `⚠ ${messageOf(err)}`;
  }
  button.disabled = false;
}

async function saveEmbedding() {
  try {
    const saved = await apiFetch('/settings/embedding', jsonBody('PUT', embeddingBody()));
    toast('Đã lưu và áp dụng nhà cung cấp Embedding!', 'ok');
    // Another model or address means another vector space: the old index is no longer searched.
    $('emb-test-result').textContent = saved.namespace_changed
      ? '⚠ Không gian vector đã đổi: tài liệu đã lập chỉ mục cần được xử lý lại thì mới tìm được.'
      : '';
    loadEmbeddingSettings();
    refreshSummary();
  } catch (err) {
    toast(`Lỗi lưu Embedding: ${messageOf(err)}`, 'err');
  }
}

/* ---------- Drive limits, connection and role ---------- */

function applyRole() {
  document.querySelectorAll<HTMLFieldSetElement>('#screen-settings fieldset').forEach((set) => (set.disabled = !canEdit));
  $('set-readonly').hidden = canEdit;
  updateSaveBar();
}

/** The Apple parser can be picked only when the server has it. */
function allowAppleParser(on: boolean) {
  appleOption().disabled = !on;
  labelAppleParser();
}

const appleOption = () => $select('feat-parser').querySelector<HTMLOptionElement>('option[value="apple"]')!;

/** A saved choice stays visible, with the reason it cannot run. */
function labelAppleParser() {
  const option = appleOption();
  const name = option.textContent!.replace(' (chưa cấu hình)', '');
  option.textContent = option.disabled && savedFeatures?.parser === 'apple' ? `${name} (chưa cấu hình)` : name;
}

/** The Apple parser does not do Docling's structural chunking: the field just changed wins. */
function matchParserAndChunker(changed: EventTarget | null) {
  const parser = $select('feat-parser');
  const chunker = $select('feat-chunker');
  if (parser.value !== 'apple' || chunker.value !== 'hybrid') return;
  if (changed === parser) chunker.value = 'auto';
  else if (changed === chunker) parser.value = 'docling';
}

function renderDriveLimits(s: DriveSettings) {
  allowAppleParser(Boolean(s.swift_ml));
  const rows: [string, string][] = [
    ['Tải lên tối đa mỗi tệp', formatBytes(s.max_upload_bytes)],
    ['Lập chỉ mục tối đa mỗi tệp', formatBytes(s.max_index_bytes)],
    ['Chép lời âm thanh và video', s.transcription ? 'Đã bật' : 'Chưa cấu hình (TRANSCRIBE_BASE_URL, TRANSCRIBE_MODEL)'],
    ['Đọc ảnh, bản scan và mã QR', s.swift_ml ? 'Đã bật' : 'Chưa cấu hình (SWIFT_ML_BASE_URL)'],
    ['Đăng nhập', s.auth_enabled ? 'Bắt buộc' : 'Không bật'],
    ['Bạn', `${s.me.name} · ${ROLES[s.my_role] ?? s.my_role}`],
  ];
  $('drive-limits').innerHTML = `<div class="ml-group">${rows
    .map(([label, value]) => `<div class="ml-row"><span class="ds-text-body ml-set__label">${label}</span><span class="ds-text-body ds-fg-secondary ml-set__value">${esc(value)}</span></div>`)
    .join('')}</div>`;
}

function connectionStatus(state: '' | 'is-ok' | 'is-err', text: string) {
  $('set-conn-dot').className = `ml-set__dot ${state}`;
  $('set-conn-status').textContent = text;
}

/** The drive settings answer both "can we reach the server" and "who am I". */
async function loadDriveSettings(): Promise<boolean> {
  clearRoomBanks();
  const mine = seq;
  connectionStatus('', 'Đang kiểm tra…');
  $('drive-limits').innerHTML = `<div class="ml-group">${skeleton(3)}</div>`;
  try {
    const settings = await driveApi.settings();
    if (mine !== seq) return true;
    canEdit = settings.my_role !== 'viewer';
    $('room-banks').hidden = settings.my_role !== 'admin';
    $('room-banks-auth').hidden = settings.auth_enabled;
    if (settings.my_role === 'admin' && settings.auth_enabled) void loadRoomBanks();
    // An administrator keeps the way to delete face data when the Mac is no longer configured.
    showFaces = settings.swift_ml || settings.my_role === 'admin';
    connectionStatus('is-ok', 'Đã kết nối');
    renderDriveLimits(settings);
    applyRole();
    await loadSpaces();
    return true;
  } catch (err) {
    if (mine !== seq) return false;
    connectionStatus('is-err', `Không kết nối được: ${messageOf(err)}`);
    showError($('drive-limits'), 'Không đọc được giới hạn tệp', err, loadDriveSettings);
    showError($('set-space-list'), 'Không đọc được danh sách không gian', err, loadDriveSettings);
    return false;
  }
}

/* ---------- VDaily room banks: operator metadata only ---------- */

type RoomBank = {
  room_id: string; document_count: number; storage_bytes: number;
  indexed_count: number; failed_count: number; failed_document_ids: string[]; suspended: boolean;
};

function clearRoomBanks() {
  $('room-banks').hidden = true;
  $input('room-banks-secret').value = '';
  $('room-bank-list').replaceChildren();
  $<HTMLButtonElement>('room-banks-refresh').disabled = false;
}

function roomRow(bank: RoomBank): HTMLElement {
  const row = document.createElement('div');
  row.className = 'ml-group';
  const label = bank.suspended ? 'Mở lại' : 'Tạm khóa';
  row.innerHTML = `<div class="ml-row">
    <span class="ml-set__label">
      <span class="ds-text-body">${esc(bank.room_id)}</span>
      <span class="ds-text-callout ds-fg-secondary">
        ${bank.suspended ? 'Đã khóa' : 'Đang mở'} · ${formatBytes(bank.storage_bytes)}
        · ${formatNumber(bank.indexed_count)}/${formatNumber(bank.document_count)} tệp đã lập chỉ mục
        · ${formatNumber(bank.failed_count)} lỗi
      </span>
    </span>
    <button type="button" class="ds-btn ds-btn--secondary ds-btn--sm">${label}</button>
  </div>`;
  const path = '/' + encodeURIComponent(bank.room_id);
  row.querySelector('button')!.onclick = async () => {
    const mine = seq;
    const ok = await confirmDialog({
      title: label + ' kho tri thức?',
      message: bank.suspended
        ? `Cho phép phòng ${bank.room_id} đọc, tải lên và tìm kiếm trở lại.`
        : `Phòng ${bank.room_id} sẽ không thể xem, tải lên hoặc tìm tài liệu. Không xóa dữ liệu.`,
      confirmLabel: label, destructive: !bank.suspended,
    });
    if (ok && mine === seq) void loadRoomBanks(path, jsonBody('PATCH', { suspended: !bank.suspended }));
  };
  for (const id of bank.failed_document_ids) {
    const item = document.createElement('div');
    item.className = 'ml-row';
    item.innerHTML = `<span class="ml-set__label ds-text-callout">Mã tệp lỗi: ${esc(id)}</span>
      <button type="button" class="ds-btn ds-btn--secondary ds-btn--sm">Lập lại chỉ mục</button>`;
    item.querySelector('button')!.onclick = () => {
      void loadRoomBanks(`${path}/documents/${encodeURIComponent(id)}/reindex`, { method: 'POST' });
    };
    row.append(item);
  }
  return row;
}

async function loadRoomBanks(path = '', action?: RequestInit) {
  const mine = seq;
  const box = $('room-bank-list');
  const refresh = $<HTMLButtonElement>('room-banks-refresh');
  if (refresh.disabled || $('room-banks').hidden) return;
  const headers: Record<string, string> = {};
  if (!$('room-banks-auth').hidden) {
    const secret = $input('room-banks-secret').value.trim();
    if (!secret) {
      box.textContent = 'Nhập khóa quản trị máy chủ để xem danh sách.';
      return;
    }
    headers['X-Admin-Secret'] = secret;
  }
  refresh.disabled = true;
  box.innerHTML = skeleton(2);
  try {
    if (action) {
      await apiFetch('/admin/rooms' + path, {
        ...action, headers: { ...action.headers, ...headers }, redirect: 'error',
      });
      if (mine !== seq) return;
      toast(action.method === 'PATCH' ? 'Đã đổi quyền truy cập.' : 'Đã lập lại chỉ mục.', 'ok');
    }
    const { rooms } = await apiFetch<{ rooms: RoomBank[] }>('/admin/rooms', {
      headers, cache: 'no-store', redirect: 'error',
    });
    if (mine !== seq) return;
    box.replaceChildren(...rooms.map(roomRow));
    if (!rooms.length) box.textContent = 'Chưa có kho tri thức phòng.';
  } catch (err) {
    if (mine !== seq) return;
    if (err instanceof ApiError && err.status === 404 && !action) {
      box.textContent = 'Máy chủ chưa bật tích hợp phòng VDaily.';
    } else {
      showError(box, 'Không thể cập nhật kho tri thức phòng', err, () => void loadRoomBanks());
    }
  } finally {
    if (mine === seq) refresh.disabled = false;
  }
}

/* ---------- Spaces ---------- */

function faceButton(space: Space): HTMLElement {
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'ds-btn ds-btn--ghost ds-btn--sm';
  button.textContent = 'Khuôn mặt…';
  button.setAttribute('aria-label', `Nhóm khuôn mặt của không gian ${space.name}`);
  button.addEventListener('click', () => openFaceSheet(space));
  return button;
}

function spaceRow(space: Space): HTMLElement {
  const row = document.createElement('div');
  row.className = 'ml-row ml-set__toggle';
  row.dataset.space = space.bank_id;
  const hint = (on: boolean) =>
    `${formatNumber(space.file_count)} tệp · ${formatBytes(space.bytes)} · ${
      on ? 'Tự lập chỉ mục khi tải lên' : 'Đang tắt: tệp vẫn xem được nhưng không vào tìm kiếm và Tri thức'
    }`;
  row.innerHTML = `<span class="ml-set__label">
      <span class="ds-text-body ml-set__name" title="${esc(space.name)}">${esc(space.name)}</span>
      <span class="ds-text-callout ds-fg-secondary" data-hint>${esc(hint(space.index_enabled))}</span>
    </span>`;
  const toggle = createSwitch({
    label: `Lập chỉ mục không gian ${space.name}`,
    checked: space.index_enabled,
    onChange: async (on) => {
      toggle.el.disabled = true;
      try {
        await driveApi.updateSpace(space.bank_id, { index_enabled: on });
        row.querySelector('[data-hint]')!.textContent = hint(on);
        toast(on ? `Đã bật lập chỉ mục cho ${space.name}` : `Đã tắt lập chỉ mục cho ${space.name}`, 'ok');
        refreshSummary();
      } catch (err) {
        toggle.set(!on);
        toast(`Không đổi được: ${messageOf(err)}`, 'err');
      }
      toggle.el.disabled = false;
    },
  });
  toggle.el.disabled = !canEdit || space.my_access !== 'edit';
  if (showFaces) row.append(faceButton(space));
  row.append(toggle.el);
  return row;
}

async function loadSpaces() {
  const mine = seq;
  $('set-space-list').innerHTML = `<div class="ml-group">${skeleton(2)}</div>`;
  try {
    const spaces = await driveApi.spaces();
    if (mine !== seq) return;
    const group = document.createElement('div');
    group.className = 'ml-group';
    group.append(...spaces.map(spaceRow));
    $('set-space-list').replaceChildren(group);
  } catch (err) {
    if (mine === seq) showError($('set-space-list'), 'Không đọc được danh sách không gian', err, loadSpaces);
  }
}

/* ---------- Original file storage ---------- */

function renderUsage(u: any) {
  const line = (g: any) => `${formatBytes(g.bytes)} · ${formatNumber(g.documents)} tài liệu`;
  const sources = u.sources.map((g: any) => ({ ...g, ...(SOURCES[g.source] ?? { label: g.source, tone: 'var(--systemGray)' }) }));
  const total = sources.reduce((sum: number, g: any) => sum + g.bytes, 0);
  const extra = [
    u.trash.documents ? `Thùng rác: ${line(u.trash)}` : '',
    ...(u.banks.length > 1 ? u.banks.map((g: any) => `Bank ${g.bank_id}: ${line(g)} · ${formatNumber(g.chunks)} đoạn`) : []),
    ...(u.types.length > 1 ? u.types.map((g: any) => `${g.mime_type}: ${line(g)}`) : []),
  ].filter(Boolean);

  const limit = u.limits.max_storage_bytes;
  $('storage-total').innerHTML = `${esc(formatBytes(u.bytes))} <span class="ml-set__limit">${limit ? `trên hạn mức ${esc(formatBytes(limit))}` : 'đang dùng'}</span>`;
  $('storage-usage').innerHTML = `
    ${
      total
        ? `<div class="ml-set__composition" aria-hidden="true">${sources
            .map((g: any) => `<span style="--w:${((g.bytes / total) * 100).toFixed(2)}%;--tone:${g.tone}"></span>`)
            .join('')}</div>`
        : ''
    }
    ${sources.length ? `<ul class="ml-set__legend">${sources.map((g: any) => `<li><i style="--tone:${g.tone}" aria-hidden="true"></i>${esc(g.label)} · ${esc(line(g))}</li>`).join('')}</ul>` : ''}
    ${extra.length ? `<div class="ml-set__extra">${extra.map(esc).join('<br />')}</div>` : ''}`;
}

async function loadStorageStatus() {
  const mine = seq;
  const summary = $('storage-summary');
  const button = $<HTMLButtonElement>('btn-storage-check');
  summary.textContent = 'Đang tải…';
  button.disabled = true;

  const [backend, usage] = await Promise.allSettled([apiFetch('/settings/storage'), apiFetch('/storage/usage')]);
  button.disabled = false;
  if (mine !== seq) return;

  let where: string;
  if (backend.status === 'rejected') where = `Không thể đọc trạng thái kho: ${messageOf(backend.reason)}`;
  else if (backend.value.backend === 'local') where = 'Ổ đĩa máy chủ. Đặt các biến S3_* trong .env để dùng kho S3.';
  else {
    const s3 = backend.value;
    where = `${s3.ok ? '✓ Đã kết nối' : `⚠ Không kết nối được (${s3.error})`} · S3 ${s3.endpoint_url} · bucket ${s3.bucket}.`;
  }

  if (usage.status === 'rejected') {
    $('storage-total').textContent = '';
    $('storage-usage').replaceChildren();
    summary.textContent = `${where} Không thể đọc dung lượng: ${messageOf(usage.reason)}`;
    return;
  }
  renderUsage(usage.value);
  summary.textContent = `${formatNumber(usage.value.documents)} tài liệu · ${formatNumber(usage.value.chunks)} đoạn. ${where}`;
}

/* ---------- Screen ---------- */

/** Resolves when every section is filled; false when the server could not be reached. */
async function loadAll(): Promise<boolean> {
  seq++;
  const [connected] = await Promise.all([loadDriveSettings(), loadEmbeddingSettings(), loadFeatureSettings(), loadStorageStatus()]);
  return connected;
}

/** Another server, tenant or key: nothing read with the old one may stay on the page. */
function forget() {
  seq++;
  clearRoomBanks();
  canEdit = true; // until the new identity says otherwise
  featureKeys = {};
  savedFeatures = null;
  overridden = false;
  applyRole();
  allowAppleParser(false);
  $('emb-settings-form').hidden = true;
  $('emb-test-result').textContent = '';
  $('emb-active-summary').textContent = '';
  for (const id of ['drive-limits', 'set-space-list', 'storage-total', 'storage-usage']) $(id).replaceChildren();

  // Changed in another tab while this screen is open. The connection form loads by itself, before this runs.
  const cleared = seq;
  queueMicrotask(() => {
    if (cleared !== seq || $('screen-settings').hidden) return;
    const { endpoint, tenant } = getConnection();
    $input('api-endpoint').value = endpoint;
    $input('tenant-id').value = tenant;
    loadAll();
  });
}

function toggleSwitch(button: HTMLElement): boolean {
  const on = button.getAttribute('aria-checked') !== 'true';
  button.setAttribute('aria-checked', String(on));
  return on;
}

function initFeatureForm() {
  unit = createSegmented({
    label: 'Đơn vị kích thước đoạn',
    options: [
      { value: 'chars', label: 'Ký tự' },
      { value: 'tokens', label: 'Token' },
    ],
    value: 'tokens',
    onChange: (value: string) => {
      const [size, overlap] = DEFAULT_SIZES[value];
      $input('feat-size').value = String(size);
      $input('feat-overlap').value = String(overlap);
      updateSaveBar();
    },
  });
  unit.el.id = 'feat-size-unit';
  unit.el.dataset.feature = 'size_unit';
  $('feat-unit-slot').replaceWith(unit.el);

  const form = $<HTMLFormElement>('feat-form');
  form.querySelectorAll<HTMLButtonElement>('button[role="switch"]').forEach((button) => {
    button.addEventListener('click', () => {
      toggleSwitch(button);
      updateSaveBar();
    });
  });
  form.addEventListener('input', updateSaveBar);
  form.addEventListener('change', (ev) => {
    matchParserAndChunker(ev.target);
    updateFeatureKeyWarning();
    updateSaveBar();
  });
  form.addEventListener('submit', (ev) => {
    ev.preventDefault();
    // Send changed fields only, so the untouched ones keep following .env.
    const body = changedFeatures();
    if (!Object.keys(body).length) return;
    if ('chunk_size' in body || 'overlap' in body) body.size_unit = unit.value;
    writeFeatures(() => apiFetch('/settings/features', jsonBody('PUT', body)), 'Đã lưu và áp dụng cài đặt', 'Lỗi lưu cài đặt');
  });
  $('btn-feat-reset').addEventListener('click', () => {
    writeFeatures(() => apiFetch('/settings/features', { method: 'DELETE' }), 'Đã về mặc định của máy chủ', 'Lỗi đặt lại cài đặt');
  });
}

/** The key itself is never put back on screen, only whether one is saved. */
function renderSavedKey() {
  const saved = Boolean(getConnection().apiKey);
  $input('api-key').value = '';
  $input('api-key').placeholder = saved ? 'Đã lưu khoá' : 'Tuỳ chọn';
  $('btn-forget-key').hidden = !saved;
}

export function init() {
  onIdentityChange(forget);
  $('room-banks-refresh').addEventListener('click', () => void loadRoomBanks());
  onIdentityChange(renderSavedKey);
  renderSavedKey();
  const connection = getConnection();
  $input('api-endpoint').value = connection.endpoint;
  $input('tenant-id').value = connection.tenant;

  theme = createSegmented<Theme>({
    label: 'Giao diện',
    options: [
      { value: 'auto', label: 'Tự động' },
      { value: 'light', label: 'Sáng' },
      { value: 'dark', label: 'Tối' },
    ],
    value: getTheme(),
    onChange: setTheme,
  });
  $('theme-picker').append(theme.el);

  $('dev-mode-toggle').addEventListener('click', () => {
    const on = toggleSwitch($('dev-mode-toggle'));
    setDevMode(on);
    toast(on ? 'Đã bật Chế độ nhà phát triển' : 'Đã tắt Chế độ nhà phát triển', 'ok');
  });

  initFeatureForm();

  document.querySelectorAll<HTMLButtonElement>('[data-emb-preset]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const p = EMB_PRESETS[btn.dataset.embPreset!];
      if (!p) return;
      $select('emb-provider').value = p.provider;
      $input('emb-base-url').value = p.base_url;
      $input('emb-model').value = p.model;
      markPreset();
    });
  });
  $select('emb-provider').addEventListener('change', markPreset);
  $('btn-emb-test').addEventListener('click', testEmbedding);
  $('emb-settings-form').addEventListener('submit', (ev) => {
    ev.preventDefault();
    saveEmbedding();
  });

  $('btn-storage-check').addEventListener('click', loadStorageStatus);

  $('btn-forget-key').addEventListener('click', () => {
    setConnection({ ...getConnection(), apiKey: '' });
    $('api-key').focus();
    checkHealth();
    refreshSummary();
    loadAll();
    toast('Đã xoá khoá khỏi trình duyệt này', 'ok');
  });
  $('api-conn-form').addEventListener('submit', async (ev) => {
    ev.preventDefault();
    const saved = getConnection();
    const server = (endpoint: string) => (endpoint.trim() || '/api').replace(/\/$/, '');
    const endpoint = $input('api-endpoint').value;
    const sameServer = server(endpoint) === server(saved.endpoint);
    // An empty key field keeps the saved key, but never hands it to another server.
    const apiKey = $input('api-key').value.trim() || (sameServer ? saved.apiKey : '');
    setConnection({ endpoint, tenant: $input('tenant-id').value, apiKey });
    renderSavedKey();
    $('emb-test-result').textContent = '';
    checkHealth();
    refreshSummary();
    if (await loadAll()) toast('Đã cập nhật kết nối API', 'ok');
    else toast('Đã lưu kết nối nhưng chưa gọi được máy chủ', 'err');
  });
}

export function show(_route: Route) {
  theme.set(getTheme());
  $('dev-mode-toggle').setAttribute('aria-checked', String(isDevMode()));
  $('emb-test-result').textContent = '';
  const visit = seq + 1; // the number loadAll is about to take
  loadAll().then(() => {
    if (visit === seq) restoreScroll();
  });
}

export function hide() {
  seq++;
  clearRoomBanks();
}
