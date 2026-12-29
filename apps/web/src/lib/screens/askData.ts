/** What the Hỏi screen reads from the API: the search described by the address, and the lists around it. */
import { apiBase, apiFetch, getConnection, onIdentityChange } from '../core/api';
import { links, type Route } from '../core/router';
import { driveApi, type DocumentRecord, type DriveSettings, type Space, type Summary } from '../core/types';

export type Scope = 'all' | 'documents' | 'memory';

export type MemoryRecord = {
  id: string;
  content: string;
  session_id: string;
  timestamp: string;
  bank_id: string;
  tags: string[];
  entities: { name: string; normalized_name?: string }[];
};

export type DocumentHit = {
  chunk: {
    id: string;
    document_id: string;
    version: string;
    text: string;
    bank_id: string;
    chunk_count: number | null;
    mime_type: string;
    element_type: string | null;
    language: string | null;
    page_start: number | null;
    source_uri: string | null;
  };
  score: number;
  score_breakdown: Record<string, number>;
  low_confidence: boolean;
  filename: string;
  heading: string;
  page: number | null;
  chunk_index: number | null;
  entities: { id: string; name: string }[];
  adjacent: { prev_text: string; next_text: string };
};
export type MemoryHit = { record: MemoryRecord; score: number; score_breakdown: Record<string, number>; low_confidence: boolean; bank_id: string };

export type SearchResponse = {
  latency_ms: number;
  doc_mode: string;
  memory_strategy: string;
  documents: DocumentHit[];
  memories: MemoryHit[];
};

/** The search as the address describes it. */
export type Query = { q: string; scope: Scope; tep: string; bank: string; tag: string; type: string; month: string };

const SCOPE_PARAM: Record<Scope, 'tep' | 'ky-uc' | ''> = { all: '', documents: 'tep', memory: 'ky-uc' };

/** The Ký ức screen, on the bank that holds the memory. */
export function memoryHref(bankId: string): string {
  return `${links.memory()}?bank=${encodeURIComponent(bankId)}`;
}

export function readQuery(route: Route): Query {
  const get = (name: string) => route.query.get(name)?.trim() ?? '';
  const scope = get('pham-vi');
  return {
    q: get('q'),
    scope: scope === 'tep' ? 'documents' : scope === 'ky-uc' ? 'memory' : 'all',
    tep: get('tep'),
    bank: get('bank'),
    tag: get('nhan'),
    type: get('loai'),
    month: get('thang'),
  };
}

export function queryHref(query: Query): string {
  const href = links.ask({ q: query.q, phamVi: SCOPE_PARAM[query.scope], tep: query.tep, bank: query.bank });
  const extra = new URLSearchParams();
  for (const [name, value] of [['nhan', query.tag], ['loai', query.type], ['thang', query.month]]) {
    if (value) extra.set(name, value);
  }
  return extra.size ? `${href}${href.includes('?') ? '&' : '?'}${extra}` : href;
}

/** File filters only reach documents and the time filter only reaches memories: the scope follows them. */
export function effectiveScope(query: Query): Scope {
  if (query.tep || query.tag || query.type) return 'documents';
  if (query.month) return 'memory';
  return query.scope;
}

export function hasFilters(query: Query): boolean {
  return Boolean(query.tep || query.bank || query.tag || query.type || query.month);
}

export function search(query: Query, extra: Record<string, string>, signal: AbortSignal): Promise<SearchResponse> {
  const params = new URLSearchParams({ q: query.q, scope: effectiveScope(query), limit: '15', ...extra });
  const filters: [string, string][] = [
    ['document_id', query.tep],
    ['bank_id', query.bank],
    ['tag', query.tag],
    ['mime_type', query.type],
    ['temporal_bucket', query.month],
  ];
  for (const [name, value] of filters) if (value) params.set(name, value);
  return apiFetch<SearchResponse>(`/knowledge/search?${params}`, { signal });
}

// ---------- The lists around the search box ----------

/** `error` is set when that part could not be loaded; its value is then empty. */
export type Loaded<T> = { value: T; error: Error | null };

export type Catalog = {
  docs: Loaded<DocumentRecord[]>;
  memories: Loaded<MemoryRecord[]>;
  spaces: Space[];
  entities: string[];
  summary: Summary | null;
  role: DriveSettings['my_role'] | null;
  images: boolean; // the server reads images and scans
  identity: string; // whose lists these are, see identityKey()
};

let identity: Promise<string> | null = null;
onIdentityChange(() => (identity = null));

/** Server, tenant and principal: what belongs to one of them is never shown to another. '' while unknown. */
export function identityKey(): Promise<string> {
  if (!identity) {
    const connection = `${apiBase()}|${getConnection().tenant}`;
    identity = driveApi.settings().then(
      (settings) => `${connection}|${settings.me.principal}`,
      () => {
        identity = null; // ask again next time
        return '';
      },
    );
  }
  return identity;
}

async function attempt<T>(promise: Promise<T>, fallback: T): Promise<Loaded<T>> {
  try {
    return { value: await promise, error: null };
  } catch (err) {
    return { value: fallback, error: err as Error };
  }
}

/** One record per file (a list can hold older versions), newest change first. */
async function loadDocuments(): Promise<DocumentRecord[]> {
  const byId = new Map<string, DocumentRecord>();
  for (const doc of await apiFetch<DocumentRecord[]>('/documents')) {
    const known = byId.get(doc.id);
    if (!known || known.updated_ts < doc.updated_ts) byId.set(doc.id, doc);
  }
  return Array.from(byId.values());
}

/** /memory/records lists one bank at a time, so every bank is asked. */
async function loadMemories(): Promise<MemoryRecord[]> {
  const banks = await apiFetch<{ id: string }[]>('/memory/banks');
  const lists = await Promise.all(
    banks.map((bank) => apiFetch<MemoryRecord[]>(`/memory/records?limit=100&bank_id=${encodeURIComponent(bank.id)}`)),
  );
  return lists.flat().sort((a, b) => b.timestamp.localeCompare(a.timestamp));
}

async function loadEntities(): Promise<string[]> {
  const table = await apiFetch<{ rows: { name: string }[] }>('/knowledge/table?view=entities&limit=5&hide_single_syllable=true');
  return table.rows.map((row) => row.name);
}

export async function loadCatalog(): Promise<Catalog> {
  const [identity, docs, memories, spaces, entities, summary, settings] = await Promise.all([
    identityKey(),
    attempt(loadDocuments(), []),
    attempt(loadMemories(), []),
    attempt(driveApi.spaces(), []),
    attempt(loadEntities(), []), // suggestions are optional: without them the row is left out
    attempt<Summary | null>(driveApi.summary(), null),
    attempt<DriveSettings | null>(driveApi.settings(), null),
  ]);
  return {
    identity,
    docs,
    memories,
    spaces: spaces.value,
    entities: entities.value,
    summary: summary.value,
    role: settings.value?.my_role ?? null,
    images: Boolean(settings.value?.swift_ml),
  };
}
