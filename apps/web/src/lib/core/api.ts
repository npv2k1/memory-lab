/** HTTP access to the API: connection settings, fetch, upload, originals and pipeline runs. No UI here. */
import type { RunManifest } from './types';

export class ApiError extends Error {
  /** `status` 0 means the server could not be reached. */
  constructor(public status: number, public detail: string) {
    super(detail);
    this.name = 'ApiError';
  }
}

// ---------- Connection ----------
const ENDPOINT_KEY = 'mlab_api_endpoint';
const TENANT_KEY = 'mlab_tenant_id';
// Kept in this browser until the user removes it. Any script on this origin can read it: see `opensSafely`.
const API_KEY = 'mlab_api_key';

export type Connection = { endpoint: string; tenant: string; apiKey: string };

export function getConnection(): Connection {
  return {
    endpoint: localStorage.getItem(ENDPOINT_KEY) || '/api',
    tenant: localStorage.getItem(TENANT_KEY) || '',
    apiKey: localStorage.getItem(API_KEY) || '',
  };
}

export function setConnection(next: Connection): void {
  const before = JSON.stringify(getConnection());
  localStorage.setItem(ENDPOINT_KEY, next.endpoint.trim() || '/api');
  localStorage.setItem(TENANT_KEY, next.tenant.trim());
  const apiKey = next.apiKey.trim();
  if (apiKey) localStorage.setItem(API_KEY, apiKey);
  else localStorage.removeItem(API_KEY);
  if (JSON.stringify(getConnection()) !== before) identityChanged();
}

const identityListeners = new Set<() => void>();
const identityChanged = () => identityListeners.forEach((listener) => listener());

/** `fn` runs when the endpoint, tenant or key changes: drop everything loaded for the previous identity. */
export function onIdentityChange(fn: () => void): () => void {
  identityListeners.add(fn);
  return () => identityListeners.delete(fn);
}

// The connection is shared by every tab, so a change in another one changes who this one is.
globalThis.window?.addEventListener('storage', (ev) => {
  if (ev.key === ENDPOINT_KEY || ev.key === TENANT_KEY || ev.key === API_KEY) identityChanged();
});

// ---------- Reachability ----------
let reachable = true;
const connectionListeners = new Set<(ok: boolean) => void>();

function setReachable(ok: boolean): void {
  if (ok === reachable) return;
  reachable = ok;
  connectionListeners.forEach((listener) => listener(ok));
}

/** Told each time the server stops or starts answering. */
export function onConnectionChange(fn: (ok: boolean) => void): () => void {
  connectionListeners.add(fn);
  return () => connectionListeners.delete(fn);
}

/** Ask /health and record the answer. */
export async function probeHealth(): Promise<boolean> {
  let ok = false;
  try {
    ok = (await fetch(`${apiBase()}/health`, { headers: authHeaders(), signal: AbortSignal.timeout(8000) })).ok;
  } catch {
    // no answer
  }
  setReachable(ok);
  return ok;
}

/** A proxy answers 5xx for a server that is down, and so does a server with a bug: /health tells them apart. */
function noteStatus(status: number): void {
  if (status >= 500) probeHealth();
  else if (status < 400) setReachable(true);
}

export function apiBase(): string {
  return getConnection().endpoint.trim().replace(/\/$/, '');
}

export function authHeaders(): Record<string, string> {
  const headers: Record<string, string> = {};
  const { tenant, apiKey } = getConnection();
  if (tenant) headers['X-Tenant-ID'] = tenant;
  if (!apiKey) return headers;
  if (apiKey.toLowerCase().startsWith('bearer ')) headers['Authorization'] = apiKey;
  else headers['X-API-Key'] = apiKey;
  return headers;
}

/** Plain links, <img> and EventSource cannot send headers, so they only work when this is false. */
export function hasAuth(): boolean {
  return Object.keys(authHeaders()).length > 0;
}

// ---------- Requests ----------
/** FastAPI puts the reason in `detail`: a string, or a list of validation errors. */
function errorDetail(body: string, status: number): string {
  try {
    const { detail } = JSON.parse(body);
    if (typeof detail === 'string') return detail;
    if (Array.isArray(detail)) return detail.map((item) => item.msg ?? JSON.stringify(item)).join('; ');
  } catch {
    // not JSON: show the body itself
  }
  return body || `HTTP ${status}`;
}

async function request(url: string, init?: RequestInit): Promise<Response> {
  let res: Response;
  try {
    res = await fetch(url, { ...init, headers: { ...authHeaders(), ...(init?.headers as Record<string, string> | undefined) } });
  } catch (err) {
    if ((err as Error).name === 'AbortError') throw err;
    setReachable(false);
    throw new ApiError(0, 'Không kết nối được máy chủ');
  }
  noteStatus(res.status);
  if (!res.ok) throw new ApiError(res.status, errorDetail(await res.text(), res.status));
  return res;
}

export async function apiFetch<T = any>(path: string, init?: RequestInit): Promise<T> {
  const res = await request(apiBase() + path, init);
  if (res.status === 204) return null as T;
  return res.json();
}

/** The body of an API answer that is a file, fetched with the connection's headers. */
export async function apiBlob(path: string): Promise<Blob> {
  return (await request(apiBase() + path)).blob();
}

export function jsonBody(method: string, body: unknown): RequestInit {
  return { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) };
}

export type UploadOptions = { onProgress?: (loaded: number, total: number) => void; signal?: AbortSignal };

/** Multipart upload of one file as field `file`. XMLHttpRequest, because fetch cannot report upload progress. */
export function uploadFile<T = any>(path: string, file: File, { onProgress, signal }: UploadOptions = {}): Promise<T> {
  return new Promise((resolve, reject) => {
    const aborted = () => new DOMException('Đã huỷ tải lên', 'AbortError');
    if (signal?.aborted) return reject(aborted());
    const xhr = new XMLHttpRequest();
    xhr.open('POST', apiBase() + path);
    for (const [name, value] of Object.entries(authHeaders())) xhr.setRequestHeader(name, value);
    if (onProgress) xhr.upload.onprogress = (ev) => ev.lengthComputable && onProgress(ev.loaded, ev.total);
    xhr.onload = () => {
      noteStatus(xhr.status);
      if (xhr.status < 200 || xhr.status >= 300) return reject(new ApiError(xhr.status, errorDetail(xhr.responseText, xhr.status)));
      try {
        resolve(JSON.parse(xhr.responseText));
      } catch {
        reject(new ApiError(xhr.status, 'Máy chủ trả về dữ liệu không đọc được'));
      }
    };
    xhr.onerror = () => {
      setReachable(false);
      reject(new ApiError(0, 'Không kết nối được máy chủ'));
    };
    xhr.onabort = () => reject(aborted());
    signal?.addEventListener('abort', () => xhr.abort(), { once: true });
    const form = new FormData();
    form.append('file', file);
    xhr.send(form);
  });
}

// ---------- Originals ----------
/** URL of an original file (not HTML-escaped). */
export function sourceHref(docId: string, version: string, download = false): string {
  const path = `/documents/${encodeURIComponent(docId)}/versions/${encodeURIComponent(version)}/source`;
  return apiBase() + path + (download ? '?download=true' : '');
}

/**
 * URL usable in <img>, <video> or <iframe>. With auth set the file is fetched first and a blob: URL returned:
 * pass it to URL.revokeObjectURL when the element goes away.
 */
export async function blobUrl(docId: string, version: string): Promise<string> {
  if (!hasAuth()) return sourceHref(docId, version);
  return URL.createObjectURL(await (await request(sourceHref(docId, version))).blob());
}

/**
 * Whether a file may open on this origin, as `is_inline` on the server decides it. A blob: URL has the origin of
 * the page that made it, so a script in an HTML or SVG file would run as this app and could read the API key.
 */
function opensSafely(mime: string): boolean {
  const type = mime.split(';')[0].trim().toLowerCase();
  if (type === 'application/pdf' || /^(video|audio)\//.test(type)) return true;
  if (type.startsWith('image/')) return type !== 'image/svg+xml';
  return type.startsWith('text/') && !/html|xml/.test(type);
}

/**
 * Open (new tab) or save the file behind `url`. Without auth the browser follows the URL itself;
 * with auth the file is fetched with the headers first, and one that could run scripts is saved, not opened.
 * Call it directly from a click.
 */
export async function openUrl(url: string, { newTab = false, filename = '' } = {}): Promise<void> {
  const direct = !hasAuth();
  let tab = newTab ? window.open('', '_blank') : null; // before any await, or it is blocked as a pop-up
  try {
    const [path, hash] = url.split('#');
    let target = url;
    if (!direct) {
      const blob = await (await request(path)).blob();
      if (tab && !opensSafely(blob.type)) {
        tab.close();
        tab = null;
      }
      target = URL.createObjectURL(blob) + (hash ? `#${hash}` : '');
    }
    if (tab) {
      tab.location.href = target;
    } else {
      const link = document.createElement('a');
      link.href = target;
      link.download = filename || (direct ? '' : 'document');
      link.click();
    }
    if (!direct) window.setTimeout(() => URL.revokeObjectURL(target.split('#')[0]), 60000);
  } catch (err) {
    tab?.close();
    throw err;
  }
}

export function openSource(
  docId: string,
  version: string,
  { download = false, page, filename }: { download?: boolean; page?: number; filename?: string } = {},
): Promise<void> {
  const url = sourceHref(docId, version, download) + (page != null ? `#page=${page}` : '');
  return openUrl(url, { newTab: !download, filename });
}

// ---------- Pipeline runs ----------
const FINISHED = ['completed', 'failed', 'invalidated'];

export type RunHandlers = {
  update: (manifest: RunManifest) => void;
  done: (manifest: RunManifest) => void;
  error?: (error: unknown) => void;
};

/** Follow a run until it finishes: server-sent events, or polling when auth headers are needed. Returns stop(). */
export function watchRun(runId: string, { update, done, error }: RunHandlers): () => void {
  const path = `/runs/${encodeURIComponent(runId)}`;
  let stopped = false;
  const receive = (manifest: RunManifest) => {
    update(manifest);
    if (!FINISHED.includes(manifest.status)) return false;
    done(manifest);
    return true;
  };

  if (!hasAuth() && typeof EventSource !== 'undefined') {
    const events = new EventSource(`${apiBase()}${path}/events`);
    events.onmessage = (ev) => {
      if (receive(JSON.parse(ev.data))) events.close();
    };
    events.onerror = () => {
      events.close();
      error?.(new ApiError(0, 'Mất kết nối khi theo dõi tiến độ'));
    };
    return () => events.close();
  }

  (async () => {
    for (let attempt = 0; !stopped; attempt++) {
      try {
        if (receive(await apiFetch<RunManifest>(`${path}/manifest`))) return;
      } catch (err) {
        error?.(err);
        return;
      }
      await new Promise((resolve) => setTimeout(resolve, attempt < 100 ? 500 : 2000));
    }
  })();
  return () => {
    stopped = true;
  };
}
