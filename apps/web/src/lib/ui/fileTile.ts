import { esc } from '../core/dom';
import { fileTypeMeta } from '../core/format';

/** HTML of the square type tile shown in front of a file name. */
export function fileTile(extension: string, size: 'sm' | 'md' = 'sm'): string {
  const { label, tone } = fileTypeMeta(extension);
  return `<span class="ml-filetile ml-filetile--${size} ml-tone-${tone}" aria-hidden="true">${esc(label)}</span>`;
}
