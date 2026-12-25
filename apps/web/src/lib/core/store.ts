/** State shared between screens: current space, sidebar counts, developer mode. */
import { ApiError, apiFetch } from './api';
import { driveApi, type Summary } from './types';

const SPACE_KEY = 'mlab_space';
const DEV_KEY = 'mlab_dev_mode';

type Listener = () => void;
const listeners = new Set<Listener>();
const emit = () => listeners.forEach((listener) => listener());

/** Call `listener` after any change here. Returns the unsubscribe function. */
export function subscribe(listener: Listener): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/** bank_id of the space being worked in; null = all spaces. */
export function getSpace(): string | null {
  return localStorage.getItem(SPACE_KEY);
}

export function setSpace(bankId: string | null): void {
  if (bankId === getSpace()) return;
  if (bankId) localStorage.setItem(SPACE_KEY, bankId);
  else localStorage.removeItem(SPACE_KEY);
  emit();
  refreshSummary();
}

export function isDevMode(): boolean {
  return localStorage.getItem(DEV_KEY) === '1';
}

export function setDevMode(on: boolean): void {
  localStorage.setItem(DEV_KEY, on ? '1' : '0');
  emit();
}

let summary: Partial<Summary> | null = null;
let summaryError = '';
let hasSummaryEndpoint = true;
let pending: Promise<void> | null = null;
let stale = false;

/** Counts of the current space. Fields the server cannot tell are absent; null until loaded or after an error. */
export function getSummary(): Partial<Summary> | null {
  return summary;
}

export function getSummaryError(): string {
  return summaryError;
}

/** Older servers have no /drive/summary: take what the knowledge overview knows. */
async function fetchSummary(): Promise<Partial<Summary>> {
  if (hasSummaryEndpoint) {
    try {
      return await driveApi.summary(getSpace() ?? undefined);
    } catch (err) {
      if (!(err instanceof ApiError && err.status === 404)) throw err;
      hasSummaryEndpoint = false;
    }
  }
  const o = await apiFetch('/knowledge/overview');
  return {
    files: o.documents_count,
    indexed_files: o.documents_count,
    chunks: o.chunks_count,
    entities: o.entities_count,
    relations: o.relations_count,
    memories: o.memory_records_count,
  };
}

/** Reload the counts. Calls made while one is running are merged into one more run after it. */
export function refreshSummary(): Promise<void> {
  if (pending) {
    stale = true;
    return pending;
  }
  pending = (async () => {
    do {
      stale = false;
      try {
        summary = await fetchSummary();
        summaryError = '';
      } catch (err) {
        summary = null;
        summaryError = (err as Error).message;
      }
      emit();
    } while (stale);
    pending = null;
  })();
  return pending;
}
