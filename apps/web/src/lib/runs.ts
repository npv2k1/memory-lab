/** Starting document processing and following it, shared by the screens that show documents. */
import { apiFetch, jsonBody, watchRun } from './core/api';
import { refreshSummary } from './core/store';
import type { RunManifest } from './core/types';
import { toast } from './ui/toast';

export type RunChange = {
  docId: string;
  version: string;
  manifest: RunManifest | null; // null: the progress can no longer be followed
  finished: boolean; // reload what you show
};

const listeners = new Set<(change: RunChange) => void>();
const watching = new Set<string>();

export function onRunChange(listener: (change: RunChange) => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

function emit(change: RunChange): void {
  listeners.forEach((listener) => listener(change));
}

/** Follow a run once, however often this is called for it. */
export function trackRun(runId: string, docId: string, version: string): void {
  if (watching.has(runId)) return;
  watching.add(runId);
  watchRun(runId, {
    update: (manifest) => emit({ docId, version, manifest, finished: false }),
    done: (manifest) => {
      watching.delete(runId);
      if (manifest.status === 'completed') toast('Xử lý tài liệu hoàn tất!', 'ok');
      else if (manifest.status === 'failed') toast(`Xử lý thất bại: ${manifest.error_message || 'Lỗi không xác định'}`, 'err');
      refreshSummary();
      emit({ docId, version, manifest, finished: true });
    },
    error: () => {
      watching.delete(runId);
      emit({ docId, version, manifest: null, finished: true });
    },
  });
}

/** `config` {} lets the server use /settings/features. */
export async function startProcessing(docId: string, version: string, filename: string, config: object = {}): Promise<void> {
  try {
    const manifest = await apiFetch<RunManifest>(
      `/documents/${encodeURIComponent(docId)}/versions/${encodeURIComponent(version)}/process?background=true`,
      jsonBody('POST', config),
    );
    toast(`Đang xử lý “${filename}” trong nền…`);
    emit({ docId, version, manifest, finished: true });
    if (manifest?.pipeline_run_id) trackRun(manifest.pipeline_run_id, docId, version);
  } catch (err) {
    toast(`Lỗi xử lý “${filename}”: ${(err as Error).message}`, 'err');
  }
}
