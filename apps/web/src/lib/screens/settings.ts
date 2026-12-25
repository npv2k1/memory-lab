import { apiFetch, getConnection, jsonBody, setConnection } from '../core/api';
import { $, $input, $select, esc } from '../core/dom';
import { formatBytes, formatDateTime } from '../core/format';
import type { Route } from '../core/router';
import { isDevMode, refreshSummary, setDevMode } from '../core/store';
import { DEFAULT_SIZES } from '../reprocess';
import { checkHealth } from '../shell';
import { toast } from '../ui/toast';

const EMB_PRESETS: Record<string, { provider: string; base_url: string; model: string }> = {
  ollama: { provider: 'ollama', base_url: 'http://ollama:11434/v1', model: 'nomic-embed-text' },
  openai: { provider: 'openai', base_url: 'https://api.openai.com/v1', model: 'text-embedding-3-small' },
  lmstudio: { provider: 'lmstudio', base_url: 'http://host.docker.internal:1234/v1', model: 'text-embedding-nomic-embed-text-v1.5' },
  openrouter: { provider: 'openrouter', base_url: 'https://openrouter.ai/api/v1', model: 'openai/text-embedding-3-small' },
};

async function loadEmbeddingSettings() {
  try {
    const data = await apiFetch('/settings/embedding');
    const cfg = data.active || data;
    $select('emb-provider').value = cfg.provider || 'custom';
    $input('emb-base-url').value = cfg.base_url || '';
    $input('emb-model').value = cfg.model || '';
    $input('emb-api-key').value = '';
    // Settings saved here override EMBEDDING_* in .env until the saved file is removed.
    const source = cfg.source === 'persisted'
      ? `đã lưu từ UI${cfg.updated_at ? ` lúc ${formatDateTime(cfg.updated_at)}` : ''}, ghi đè EMBEDDING_* trong .env`
      : 'từ .env (EMBEDDING_*)';
    $('emb-active-summary').textContent = `Đang dùng: ${cfg.model} (${cfg.provider || 'custom'} · ${cfg.base_url}) · Nguồn: ${source}`;
  } catch (err: any) {
    $('emb-active-summary').textContent = `Không thể đọc cấu hình embedding: ${err.message}`;
  }
}

const featureFields = () => Array.from(document.querySelectorAll<HTMLInputElement | HTMLSelectElement>('[data-feature]'));
let featureKeys: Record<string, boolean> = {};
let savedFeatures: Record<string, unknown> = {};

function readFeatureField(el: HTMLInputElement | HTMLSelectElement) {
  if (el instanceof HTMLInputElement && el.type === 'checkbox') return el.checked;
  if (el.type === 'number') return el.value === '' ? null : Number(el.value);
  return el.value;
}

function updateFeatureKeyWarning() {
  const missing = [
    $select('feat-reranker').value === 'cross_encoder' && !featureKeys.cross_encoder && 'Cross-encoder sẽ dùng rerank nội bộ',
    $select('feat-classifier').value === 'decisions' && !featureKeys.decisions && 'Decisions API sẽ dùng luật từ khoá',
  ].filter(Boolean);
  $('feat-key-warning').hidden = !missing.length;
  $('feat-key-warning').textContent = missing.length ? `⚠ Máy chủ chưa có OG_API_KEY: ${missing.join('; ')}.` : '';
}

function showFeatureSettings(data: any) {
  featureKeys = data.provider_keys;
  savedFeatures = data.settings;
  featureFields().forEach((el) => {
    const value = data.settings[el.dataset.feature!];
    if (el instanceof HTMLInputElement && el.type === 'checkbox') el.checked = value;
    else el.value = value ?? '';
  });
  $('feat-summary').textContent = data.overridden.length
    ? `Đã lưu lúc ${formatDateTime(data.updated_at)}, ghi đè mặc định trong .env`
    : 'Đang dùng mặc định trong .env';
  updateFeatureKeyWarning();
  $<HTMLButtonElement>('btn-feat-save').disabled = false;
  $<HTMLButtonElement>('btn-feat-reset').disabled = !data.overridden.length;
}

async function loadFeatureSettings() {
  try {
    showFeatureSettings(await apiFetch('/settings/features'));
  } catch (err: any) {
    $('feat-summary').textContent = `Không thể đọc cài đặt: ${err.message}`;
  }
}

async function loadStorageStatus() {
  const el = $('storage-summary');
  el.textContent = 'Đang kiểm tra…';
  try {
    const st = await apiFetch('/settings/storage');
    if (st.backend === 'local') el.textContent = 'Lưu trên ổ đĩa máy chủ. Đặt các biến S3_* trong .env để dùng kho S3.';
    else el.textContent = `${st.ok ? '✓ Đã kết nối' : `⚠ Không kết nối được (${st.error})`} · S3 ${st.endpoint_url} · bucket ${st.bucket}`;
  } catch (err: any) {
    el.textContent = `Không thể đọc trạng thái kho: ${err.message}`;
  }
  try {
    const u = await apiFetch('/storage/usage');
    const line = (g: any) => `${formatBytes(g.bytes)} · ${g.documents} tài liệu · ${g.chunks} đoạn`;
    const limit = u.limits.max_storage_bytes;
    const sources: Record<string, string> = { upload: 'Tải lên', web: 'Từ web' };
    const rows = [
      `<strong>Đang dùng ${esc(line(u))}</strong>${limit ? ` (hạn mức ${esc(formatBytes(limit))})` : ''}`,
      u.trash.documents ? `Thùng rác: ${esc(formatBytes(u.trash.bytes))} · ${u.trash.documents} tài liệu` : '',
      ...(u.banks.length > 1 ? u.banks.map((g: any) => `Bank ${esc(g.bank_id)}: ${esc(line(g))}`) : []),
      ...(u.sources.length > 1 ? u.sources.map((g: any) => `${esc(sources[g.source] || g.source)}: ${esc(line(g))}`) : []),
      ...(u.types.length > 1 ? u.types.map((g: any) => `${esc(g.mime_type)}: ${esc(line(g))}`) : []),
    ];
    $('storage-usage').innerHTML = rows.filter(Boolean).join('<br />');
  } catch (err: any) {
    $('storage-usage').textContent = `Không thể đọc dung lượng: ${err.message}`;
  }
}

const embeddingBody = () => ({
  provider: $select('emb-provider').value,
  base_url: $input('emb-base-url').value.trim(),
  model: $input('emb-model').value.trim(),
  api_key: $input('emb-api-key').value.trim() || null,
});

export function init() {
  const connection = getConnection();
  $input('api-endpoint').value = connection.endpoint;
  $input('tenant-id').value = connection.tenant;

  $input('dev-mode-toggle').addEventListener('change', () => {
    const on = $input('dev-mode-toggle').checked;
    setDevMode(on);
    toast(on ? 'Đã bật Chế độ nhà phát triển' : 'Đã tắt Chế độ nhà phát triển', 'ok');
  });

  document.querySelectorAll<HTMLButtonElement>('[data-emb-preset]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const p = EMB_PRESETS[btn.dataset.embPreset!];
      if (!p) return;
      $select('emb-provider').value = p.provider;
      $input('emb-base-url').value = p.base_url;
      $input('emb-model').value = p.model;
    });
  });

  $('btn-emb-test').addEventListener('click', async () => {
    const resEl = $('emb-test-result');
    resEl.textContent = 'Đang kiểm tra…';
    try {
      const data = await apiFetch('/settings/embedding/test', jsonBody('POST', embeddingBody()));
      resEl.textContent = data.ok ? `✓ Kết nối thành công (chiều vector: ${data.dimensions}, ${data.latency_ms} ms)` : `⚠ ${data.error}`;
    } catch (err: any) {
      resEl.textContent = `⚠ ${err.message}`;
    }
  });

  $('emb-settings-form').addEventListener('submit', async (ev) => {
    ev.preventDefault();
    try {
      await apiFetch('/settings/embedding', jsonBody('PUT', embeddingBody()));
      toast('Đã lưu và áp dụng nhà cung cấp Embedding!', 'ok');
      loadEmbeddingSettings();
    } catch (err: any) {
      toast(`Lỗi lưu Embedding: ${err.message}`, 'err');
    }
  });

  $select('feat-size-unit').addEventListener('change', () => {
    const [size, overlap] = DEFAULT_SIZES[$select('feat-size-unit').value];
    $input('feat-size').value = String(size);
    $input('feat-overlap').value = String(overlap);
  });
  $select('feat-reranker').addEventListener('change', updateFeatureKeyWarning);
  $select('feat-classifier').addEventListener('change', updateFeatureKeyWarning);
  $('btn-storage-check').addEventListener('click', loadStorageStatus);

  $('feat-form').addEventListener('submit', async (ev) => {
    ev.preventDefault();
    try {
      // Send changed fields only, so the untouched ones keep following .env.
      const body: Record<string, unknown> = Object.fromEntries(
        featureFields()
          .map((el) => [el.dataset.feature!, readFeatureField(el)] as const)
          .filter(([name, value]) => value !== savedFeatures[name]),
      );
      if ('chunk_size' in body || 'overlap' in body) body.size_unit = $select('feat-size-unit').value;
      showFeatureSettings(await apiFetch('/settings/features', jsonBody('PUT', body)));
      refreshSummary();
      toast('Đã lưu và áp dụng cài đặt', 'ok');
    } catch (err: any) {
      toast(`Lỗi lưu cài đặt: ${err.message}`, 'err');
    }
  });

  $('btn-feat-reset').addEventListener('click', async () => {
    try {
      showFeatureSettings(await apiFetch('/settings/features', { method: 'DELETE' }));
      toast('Đã về mặc định của máy chủ', 'ok');
    } catch (err: any) {
      toast(`Lỗi đặt lại cài đặt: ${err.message}`, 'err');
    }
  });

  $('api-conn-form').addEventListener('submit', async (ev) => {
    ev.preventDefault();
    setConnection({
      endpoint: $input('api-endpoint').value,
      tenant: $input('tenant-id').value,
      apiKey: $input('api-key').value,
    });
    await Promise.all([checkHealth(), refreshSummary(), loadEmbeddingSettings(), loadFeatureSettings(), loadStorageStatus()]);
    toast('Đã cập nhật kết nối API', 'ok');
  });
}

export function show(_route: Route) {
  $input('dev-mode-toggle').checked = isDevMode();
  loadEmbeddingSettings();
  loadFeatureSettings();
  loadStorageStatus();
}

export function hide() {}
