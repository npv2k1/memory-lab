/** Vietnamese formatting shared by every screen. */

const number = new Intl.NumberFormat('vi-VN', { maximumFractionDigits: 1 });

export function formatNumber(value: number): string {
  return number.format(value);
}

/** "825 B", "1,2 KB", "24 MB". One decimal only below 10. */
export function formatBytes(bytes: number): string {
  if (!bytes) return '0 B';
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  const step = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1);
  const value = bytes / 1024 ** step;
  return `${formatNumber(value < 10 ? value : Math.round(value))} ${units[step]}`;
}

/** The API sends ISO strings, and file times as Unix seconds. */
export function toDate(value: string | number | Date): Date {
  return typeof value === 'number' ? new Date(value * 1000) : new Date(value);
}

export function formatDate(value: string | number | Date): string {
  return toDate(value).toLocaleDateString('vi-VN', { day: '2-digit', month: '2-digit', year: 'numeric' });
}

export function formatTime(value: string | number | Date): string {
  return toDate(value).toLocaleTimeString('vi-VN', { hour: '2-digit', minute: '2-digit' });
}

export function formatDateTime(value: string | number | Date): string {
  return `${formatDate(value)} ${formatTime(value)}`;
}

/** Calendar days between the date and today (0 = today), in the browser's time zone. */
export function daysAgo(date: Date, now = new Date()): number {
  const day = (d: Date) => Date.UTC(d.getFullYear(), d.getMonth(), d.getDate());
  return Math.round((day(now) - day(date)) / 86400000);
}

/** "Vừa xong", "Hôm nay, 09:40", "Hôm qua", "2 ngày trước", then the date. */
export function formatRelativeTime(value: string | number | Date | null | undefined): string {
  if (!value) return '';
  const date = toDate(value);
  if (Number.isNaN(date.getTime())) return String(value);
  if (Date.now() - date.getTime() < 60_000) return 'Vừa xong';
  const days = daysAgo(date);
  if (days <= 0) return `Hôm nay, ${formatTime(date)}`;
  if (days === 1) return 'Hôm qua';
  if (days <= 7) return `${days} ngày trước`;
  return formatDate(date);
}

export type Tone = 'red' | 'teal' | 'indigo' | 'pink' | 'green' | 'brown' | 'purple' | 'gray';

const TONES: Record<Exclude<Tone, 'gray'>, string[]> = {
  red: ['pdf'],
  indigo: ['doc', 'docx', 'mp4', 'mov', 'webm', 'mkv', 'avi', 'ppt', 'pptx'],
  teal: ['png', 'jpg', 'jpeg', 'gif', 'webp', 'svg', 'heic', 'bmp', 'tif', 'tiff', 'avif'],
  pink: ['mp3', 'm4a', 'wav', 'ogg', 'flac', 'aac'],
  green: ['xls', 'xlsx', 'csv', 'ods'],
  brown: ['zip', 'tar', 'gz', 'tgz', 'rar', '7z'],
  purple: ['fig', 'sketch', 'psd', 'ai', 'xd'],
};

export function extensionOf(filename: string): string {
  const dot = filename.lastIndexOf('.');
  return dot > 0 ? filename.slice(dot + 1).toLowerCase() : '';
}

/** Label and colour of the square tile in front of a file name. */
export function fileTypeMeta(extension: string): { label: string; tone: Tone } {
  const ext = extension.toLowerCase();
  const tone = (Object.keys(TONES) as (keyof typeof TONES)[]).find((name) => TONES[name].includes(ext));
  return { label: ext ? ext.slice(0, 4).toUpperCase() : 'TỆP', tone: tone ?? 'gray' };
}

export function splitTags(value: string): string[] {
  return value.split(',').map((tag) => tag.trim()).filter(Boolean);
}
