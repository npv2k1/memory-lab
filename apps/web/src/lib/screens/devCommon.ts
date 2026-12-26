/** Small pieces shared by the developer screens. */
import { driveApi } from '../core/types';
import { errorState } from '../ui/states';

/** Viewers get no editing buttons. If the role cannot be read, the server still refuses their writes. */
export async function canWrite(): Promise<boolean> {
  try {
    return (await driveApi.settings()).my_role !== 'viewer';
  } catch {
    return true; // the screen's own request reports the failure
  }
}

export function showError(box: HTMLElement, title: string, err: unknown, retry: () => void): void {
  box.innerHTML = errorState(title, err, { retry: true });
  box.querySelector('[data-retry]')?.addEventListener('click', retry); // a sign-in error has a link instead
}
