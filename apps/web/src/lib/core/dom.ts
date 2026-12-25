export const $ = <T extends HTMLElement = HTMLElement>(id: string) => document.getElementById(id) as T;
export const $input = (id: string) => $<HTMLInputElement>(id);
export const $select = (id: string) => $<HTMLSelectElement>(id);

/** Escape text for use inside HTML, both in content and in quoted attributes. */
export function esc(value: unknown): string {
  return String(value ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

/** One listener on `root` for every current and future element matching `selector`. Returns the unbind function. */
export function delegate<K extends keyof HTMLElementEventMap>(
  root: HTMLElement | Document,
  type: K,
  selector: string,
  handler: (element: HTMLElement, event: HTMLElementEventMap[K]) => void,
): () => void {
  const listener = (event: Event) => {
    const element = (event.target as Element).closest?.<HTMLElement>(selector);
    if (element && root.contains(element)) handler(element, event as HTMLElementEventMap[K]);
  };
  root.addEventListener(type, listener);
  return () => root.removeEventListener(type, listener);
}

/** Choose a value in a <select>, adding the option when the list does not have it (yet). */
export function setSelectValue(select: HTMLSelectElement, value: string): void {
  if (value && !Array.from(select.options).some((o) => o.value === value)) select.add(new Option(value, value));
  select.value = value;
}
