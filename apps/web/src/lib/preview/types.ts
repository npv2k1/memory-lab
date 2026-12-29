/** What the preview screen and its viewers share. */
import type { DriveFileDetail, Preview } from '../core/types';

/** A block's place on its page, from the top left; `width` and `height` are the page in the same unit. */
export type BlockBox = { page: number; l: number; t: number; r: number; b: number; width: number; height: number; main?: boolean };

/** One chunk of GET /documents/{id}/versions/{v}/detail. */
export type Chunk = {
  id: string;
  index: number;
  text: string;
  heading: string;
  page: number | null;
  line_start: number | null;
  element_type: string;
  symbol: string | null;
  boxes?: BlockBox[]; // apple parser only; older servers omit it
  main_page?: number; // where most of the chunk is, past its overlap; apple parser only
  entities: { id: string; name: string }[];
};

export type DocDetail = {
  chunks: Chunk[];
  top_entities: { id: string; name: string; mentions: number }[];
};

export type PreviewOf<T extends Preview['type']> = Extract<Preview, { type: T }>;

export type Host = {
  file: DriveFileDetail;
  version: string;
  stage: HTMLElement; // the middle area, empty when the viewer starts
  rail: HTMLElement; // page thumbnails, hidden unless the viewer shows it
  tools: HTMLElement; // centre of the top bar
  actions: HTMLElement; // viewer buttons at the right of the top bar
  meta: (parts: string[]) => void; // extra words under the file name
  changed?: () => void; // the file on the server is no longer what was read
};

export type VersionRef = { version: string; number: number };

/** Each viewer drops its own late results after destroy(). */
export type Viewer = {
  setChunks?: (chunks: Chunk[]) => void;
  /** Highlight and scroll to it. `asked`: the user chose it just now, so show it even if it was shown before. */
  select?: (chunk: Chunk | null, asked?: boolean) => void;
  zoom?: (step: 1 | -1 | 0) => void; // 0 = back to fit
  compare?: (from: VersionRef, to: VersionRef) => void; // text files only
  destroy?: () => void;
};
