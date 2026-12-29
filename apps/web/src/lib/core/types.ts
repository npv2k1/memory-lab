/** Types of docs/drive.md (plus the older document and run shapes) and one typed function per Drive endpoint. */
import { apiFetch, jsonBody, uploadFile, type UploadOptions } from './api';

export type Kind = 'document' | 'code' | 'image' | 'video' | 'audio' | 'sheet' | 'archive' | 'design' | 'other';
export type Role = 'viewer' | 'editor' | 'admin';
export type Access = 'edit' | 'view';
export type Person = { principal: string; name: string; role?: Role };
export type AccessPolicy = { everyone: Access | 'none'; people: Record<string, Access> };
export type PathItem = { id: string; name: string };

export type SearchState = 'searchable' | 'processing' | 'failed' | 'not_indexed' | 'storage_only' | 'excluded';

/** `File` in the contract; renamed so it does not shadow the DOM File. */
export type DriveFile = {
  id: string;
  version: string;
  filename: string;
  extension: string;
  kind: Kind;
  mime_type: string;
  size_bytes: number;
  owner: Person;
  created_at: string;
  modified_at: string;
  modified_by: Person;
  bank_id: string;
  folder_id: string | null;
  path: PathItem[];
  tags: string[];
  source: string;
  source_uri: string | null;
  version_number: number;
  version_count: number;
  search: {
    state: SearchState;
    chunk_count: number;
    entity_count: number;
    run_id: string | null;
    progress: number;
    stage: string | null;
    stages: Record<string, string>;
    error: string | null;
    updated_at: string | null;
  };
  auto_index: boolean;
  my_access: Access;
  shared: boolean;
  has_translation?: boolean; // a Vietnamese translation that goes to the trash with it
};
export type FileVersion = { version: string; number: number; size_bytes: number; created_at: string; created_by: Person; current: boolean };
export type DriveFileDetail = DriveFile & { versions: FileVersion[] };

export type Folder = {
  id: string;
  name: string;
  bank_id: string;
  parent_id: string | null;
  path: PathItem[];
  owner: Person;
  created_at: string;
  file_count: number;
  kinds: Partial<Record<Kind, number>>;
  index_enabled: boolean;
  my_access: Access;
  shared: boolean;
  shared_with: number;
};
export type Space = {
  bank_id: string;
  name: string;
  description: string;
  index_enabled: boolean;
  file_count: number;
  bytes: number;
  my_access: Access;
  shared: boolean;
};
export type Listing = {
  space: Space;
  folder: Folder | null;
  folders: Folder[];
  files: DriveFile[];
  usage: { bytes: number; limit_bytes: number | null; trash_bytes: number; backend: 'local' | 's3' };
};
export type ListingRange = { date_from?: string; date_to?: string; amount_min?: number; amount_max?: number; language?: string };
export type ListingQuery = { bank_id?: string; folder_id?: string; recursive?: boolean; q?: string; kind?: Kind } & ListingRange;

export type Summary = {
  files: number;
  indexed_files: number;
  storage_only_files: number;
  processing: number;
  failed: number;
  chunks: number;
  entities: number;
  relations: number;
  memories: number;
  trash: number;
  size_unit: 'tokens' | 'chars';
  chunk_size: number;
  overlap: number;
};
export type DriveSettings = {
  transcription: boolean;
  swift_ml: boolean; // images, scanned PDFs and QR codes can be read; older servers omit it
  max_upload_bytes: number;
  max_index_bytes: number;
  backend: 'local' | 's3';
  auth_enabled: boolean;
  me: Person;
  my_role: Role;
};

export type SpeechOptions = {
  options: { locale: string; service: 'transcribe' | 'swift_ml' }[];
  default: string | null;
  note: string | null;
};
export type VideoState = {
  available: boolean;
  applicable: boolean;
  indexed: boolean; // what the key frame shows is in search
  video: { duration_ms: number; key_frame_ms: number; highlights: { start_ms: number; duration_ms: number }[]; note: string | null } | null;
  job: Job | null;
};

export type TargetType = 'files' | 'folders' | 'spaces';
export type Sharing = {
  target: { type: TargetType; id: string; name: string; file_count: number };
  owner: Person | null;
  access: AccessPolicy | null;
  effective: AccessPolicy;
  inherited_from: { type: 'folders' | 'spaces'; id: string; name: string } | null;
  people: (Person & { access: Access })[];
  member_count: number;
  can_edit: boolean;
};

export type ActivityAction =
  | 'uploaded' | 'versioned' | 'renamed' | 'moved' | 'tagged' | 'shared'
  | 'indexed' | 'index_failed' | 'trashed' | 'restored' | 'transcribed';
export type Activity = { at: string; actor: Person; action: ActivityAction; detail: string; version: string | null };

export type Preview = { kind: Kind; mime_type: string; size_bytes: number; filename: string; version: string } & (
  | { type: 'pdf' | 'image' | 'video' | 'audio' }
  | { type: 'text'; language: string | null; markdown: boolean; text: string; line_count: number; truncated: boolean }
  | { type: 'sheet'; sheets: { name: string; rows: string[][]; row_count: number; column_count: number }[]; truncated: boolean }
  | {
      type: 'archive';
      entries: { path: string; dir: boolean; size: number }[];
      file_count: number;
      total_size: number;
      truncated: boolean;
      extractable: boolean;
    }
  | { type: 'blocks'; blocks: { type: string; text: string }[] }
  | { type: 'none'; reason: string }
);

export type DiffRow = { type: 'same' | 'add' | 'del' | 'skip'; text: string; a: number | null; b: number | null };
export type Diff = { from: string; to: string; rows: DiffRow[]; truncated: boolean };
export type Citation = { query: string; chunk_id: string; chunk_index: number; heading: string | null; at: string };
export type ExtractResult = { folder: Folder; files: number; skipped: { name: string; reason: string }[] };
export type Job = { id: string; status: string; [key: string]: unknown };

export type FieldValue = {
  value: string | number | null; // null: nothing safe to show
  in_source: boolean;
  page: number | null;
  raw?: string | null; // what was read when it has no value
  currency?: string; // an amount that is not đồng
  verified?: boolean; // item numbers: found in the line of the item
};
export type QuickEntry = { text: string; value: string | number | null; page: number | null };
export type Insights = {
  schema: number;
  version: string;
  quick: Record<'dates' | 'money' | 'phones' | 'emails' | 'addresses', QuickEntry[]> | null;
  doc_type: string | null;
  fields: Record<string, FieldValue>;
  items: Record<string, FieldValue>[];
  needs_review: string[];
  summary: string | null;
  summary_partial: boolean;
  summary_unverified: boolean;
  suggested_tags: string[];
  analyzed_at: string | null;
  language?: string | null; // detected by the analysis
};
export type InsightState = { available: boolean; insights: Insights | null; job: Job | null; outdated: boolean };

// ---------- Documents and runs (the API that was there before Drive) ----------
export type RunManifest = {
  pipeline_run_id: string;
  status: string;
  progress?: number;
  current_stage?: string;
  stages?: Record<string, string>;
  chunk_count?: number;
  error_message?: string | null;
  error_type?: string | null;
  updated_at?: string | null;
};
export type DocumentRecord = {
  id: string;
  version: string;
  filename: string;
  extension: string;
  mime_type: string;
  size_bytes: number;
  updated_ts: number;
  bank_id: string;
  tags: string[];
  source: string;
  source_uri: string | null;
  content_hash: string;
  latest_run: RunManifest | null;
  purge_after?: string;
  trashed_at?: string;
};

/** What POST /documents answers: the stored document, without the listing's size, extension and run. */
export type UploadedDocument = Omit<DocumentRecord, 'extension' | 'size_bytes' | 'updated_ts' | 'latest_run'>;

// ---------- Endpoints ----------
const id = encodeURIComponent;

function query(params: Record<string, string | number | boolean | string[] | null | undefined>): string {
  const search = new URLSearchParams();
  for (const [name, value] of Object.entries(params)) {
    if (value === undefined || value === null || value === '') continue;
    for (const item of Array.isArray(value) ? value : [value]) search.append(name, String(item));
  }
  return search.size ? `?${search}` : '';
}

export const driveApi = {
  summary: (bankId?: string) => apiFetch<Summary>(`/drive/summary${query({ bank_id: bankId })}`),
  settings: () => apiFetch<DriveSettings>('/drive/settings'),
  spaces: () => apiFetch<Space[]>('/drive/spaces'),
  updateSpace: (bankId: string, patch: { index_enabled: boolean }) =>
    apiFetch<Space>(`/drive/spaces/${id(bankId)}`, jsonBody('PATCH', patch)),
  listing: (params: ListingQuery = {}) => apiFetch<Listing>(`/drive${query(params)}`),

  folders: (bankId?: string) => apiFetch<Folder[]>(`/drive/folders${query({ bank_id: bankId })}`),
  createFolder: (body: { name: string; parent_id?: string | null; bank_id: string }) =>
    apiFetch<Folder>('/drive/folders', jsonBody('POST', body)),
  updateFolder: (folderId: string, patch: { name?: string; parent_id?: string | null; index_enabled?: boolean | null }) =>
    apiFetch<Folder>(`/drive/folders/${id(folderId)}`, jsonBody('PATCH', patch)),
  deleteFolder: (folderId: string) =>
    apiFetch<{ deleted: boolean; trashed_files: number; folders: number }>(`/drive/folders/${id(folderId)}`, { method: 'DELETE' }),

  /** POST /documents: the space follows `folder_id` when given. */
  upload: (
    file: File,
    { folder_id, bank_id, tags, ...options }: { folder_id?: string; bank_id?: string; tags?: string[] } & UploadOptions = {},
  ) => uploadFile<UploadedDocument>(`/documents${query({ folder_id, bank_id, tags })}`, file, options),

  file: (fileId: string) => apiFetch<DriveFileDetail>(`/drive/files/${id(fileId)}`),
  updateFile: (fileId: string, patch: { filename?: string; folder_id?: string | null; tags?: string[] }) =>
    apiFetch<DriveFile>(`/drive/files/${id(fileId)}`, jsonBody('PATCH', patch)),
  uploadVersion: (fileId: string, file: File, options?: UploadOptions) =>
    uploadFile<DriveFile>(`/drive/files/${id(fileId)}/versions`, file, options),
  preview: (fileId: string, version?: string) => apiFetch<Preview>(`/drive/files/${id(fileId)}/preview${query({ version })}`),
  diff: (fileId: string, from: string, to: string) => apiFetch<Diff>(`/drive/files/${id(fileId)}/diff${query({ from, to })}`),
  activity: (fileId: string) => apiFetch<Activity[]>(`/drive/files/${id(fileId)}/activity`),
  citations: (fileId: string) => apiFetch<Citation[]>(`/drive/files/${id(fileId)}/citations`),
  extract: (fileId: string) => apiFetch<ExtractResult>(`/drive/files/${id(fileId)}/extract`, { method: 'POST' }),
  transcribeOptions: (fileId: string, signal?: AbortSignal) =>
    apiFetch<SpeechOptions>(`/drive/files/${id(fileId)}/transcribe`, { signal }),
  // `locale` "" is the TRANSCRIBE_* service; it is left out only when there is nothing to choose.
  transcribe: (fileId: string, locale?: string) =>
    apiFetch<Job>(`/drive/files/${id(fileId)}/transcribe${locale === undefined ? '' : `?locale=${encodeURIComponent(locale)}`}`, { method: 'POST' }),
  videoInfo: (fileId: string, version: string, signal?: AbortSignal) =>
    apiFetch<VideoState>(`/drive/files/${id(fileId)}/video${query({ version })}`, { signal }),
  analyzeVideo: (fileId: string) => apiFetch<Job>(`/drive/files/${id(fileId)}/video`, { method: 'POST' }),
  insights: (fileId: string, version?: string, signal?: AbortSignal) =>
    apiFetch<InsightState>(`/drive/files/${id(fileId)}/insights${query({ version })}`, { signal }),
  analyze: (fileId: string) => apiFetch<Job>(`/drive/files/${id(fileId)}/insights`, { method: 'POST' }),

  members: () => apiFetch<Person[]>('/drive/members'),
  sharing: (type: TargetType, targetId: string) => apiFetch<Sharing>(`/drive/${type}/${id(targetId)}/access`),
  setSharing: (type: TargetType, targetId: string, access: AccessPolicy | null) =>
    apiFetch<Sharing>(`/drive/${type}/${id(targetId)}/access`, jsonBody('PUT', { access })),

  emptyTrash: () => apiFetch<{ purged: number }>('/drive/trash/empty', { method: 'POST' }),
  trashed: () => apiFetch<(DocumentRecord & { chunk_count?: number })[]>('/documents?status=trashed'),
};
