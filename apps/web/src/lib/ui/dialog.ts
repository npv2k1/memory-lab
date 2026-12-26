/** Modal dialogs on the native <dialog>: focus trap and Esc come from the browser. */
import { icon } from './icons';

export type ButtonVariant = 'primary' | 'secondary' | 'destructive' | 'ghost';

export function dialogButton(
  label: string,
  { variant = 'secondary' as ButtonVariant, type = 'button' as 'button' | 'submit', form = '', id = '', onClick = undefined as undefined | (() => void) } = {},
): HTMLButtonElement {
  const button = document.createElement('button');
  button.type = type;
  button.className = `ds-btn ds-btn--${variant}`;
  button.textContent = label;
  if (id) button.id = id;
  if (form) button.setAttribute('form', form); // submit a form that lives in the dialog body
  if (onClick) button.addEventListener('click', onClick);
  return button;
}

export type DialogOptions = {
  title: string;
  subtitle?: string;
  body?: string | Node; // a string is HTML: escape anything from data
  footer?: HTMLElement[];
  id?: string;
};

export type Dialog = {
  el: HTMLDialogElement;
  body: HTMLElement;
  close: (result?: string) => void;
  closed: Promise<string>; // resolves with `result`, '' when dismissed
};

let count = 0;

export function openDialog({ title, subtitle, body, footer, id }: DialogOptions): Dialog {
  const opener = document.activeElement as HTMLElement | null;
  const titleId = `dialog-title-${++count}`;
  const el = document.createElement('dialog');
  el.className = 'ds-modal';
  if (id) el.id = id;
  el.setAttribute('aria-labelledby', titleId);
  el.innerHTML = `
    <div class="ds-dialog__surface">
      <header class="ds-dialog__header">
        <div>
          <h2 class="ds-dialog__title" id="${titleId}"></h2>
          <p class="ds-dialog__subtitle" hidden></p>
        </div>
        <button type="button" class="ds-dialog__close" aria-label="Đóng">${icon('close', { size: 14 })}</button>
      </header>
      <div class="ds-dialog__body"></div>
      <footer class="ds-dialog__footer" hidden></footer>
    </div>`;
  el.querySelector('.ds-dialog__title')!.textContent = title;
  if (subtitle) {
    const line = el.querySelector<HTMLElement>('.ds-dialog__subtitle')!;
    line.textContent = subtitle;
    line.hidden = false;
  }
  const bodyEl = el.querySelector<HTMLElement>('.ds-dialog__body')!;
  if (typeof body === 'string') bodyEl.innerHTML = body;
  else if (body) bodyEl.append(body);
  else bodyEl.remove();
  if (footer?.length) {
    const footerEl = el.querySelector<HTMLElement>('.ds-dialog__footer')!;
    footerEl.append(...footer);
    footerEl.hidden = false;
  }

  const closed = new Promise<string>((resolve) => {
    const dismiss = () => el.close(); // Back or a link inside: the dialog belongs to the page it opened on
    window.addEventListener('hashchange', dismiss);
    el.addEventListener('close', () => {
      window.removeEventListener('hashchange', dismiss);
      el.remove();
      if (opener?.isConnected) opener.focus();
      resolve(el.returnValue);
    });
  });
  const close = (result = '') => el.close(result);
  el.querySelector('.ds-dialog__close')!.addEventListener('click', () => close());
  document.body.append(el);
  el.showModal();
  el.querySelector<HTMLElement>('[autofocus]')?.focus();
  return { el, body: bodyEl, close, closed };
}

export async function confirmDialog({
  title,
  message,
  confirmLabel,
  cancelLabel = 'Huỷ',
  destructive = false,
}: {
  title: string;
  message: string;
  confirmLabel: string;
  cancelLabel?: string;
  destructive?: boolean;
}): Promise<boolean> {
  const text = document.createElement('p');
  text.textContent = message;
  const cancel = dialogButton(cancelLabel, { onClick: () => dialog.close() });
  const confirm = dialogButton(confirmLabel, { variant: destructive ? 'destructive' : 'primary', onClick: () => dialog.close('ok') });
  // The safe choice has the focus when the action destroys something.
  (destructive ? cancel : confirm).autofocus = true;
  const dialog = openDialog({ title, body: text, footer: [cancel, confirm] });
  return (await dialog.closed) === 'ok';
}

/** One text field. Resolves with the trimmed value, or null when dismissed. Empty input cannot be submitted. */
export async function promptDialog({
  title,
  label,
  value = '',
  placeholder = '',
  confirmLabel = 'Lưu',
}: {
  title: string;
  label: string;
  value?: string;
  placeholder?: string;
  confirmLabel?: string;
}): Promise<string | null> {
  const formId = `dialog-form-${++count}`;
  const form = document.createElement('form');
  form.id = formId;
  form.className = 'ds-field';
  form.innerHTML = `<label class="ds-field__label" for="${formId}-input"></label><input id="${formId}-input" class="ds-input" required autofocus autocomplete="off" />`;
  form.querySelector('label')!.textContent = label;
  const input = form.querySelector('input')!;
  input.value = value;
  input.placeholder = placeholder;
  let result: string | null = null;
  form.addEventListener('submit', (ev) => {
    ev.preventDefault();
    if (!input.value.trim()) return input.focus();
    result = input.value.trim();
    dialog.close('ok');
  });
  const dialog = openDialog({
    title,
    body: form,
    footer: [dialogButton('Huỷ', { onClick: () => dialog.close() }), dialogButton(confirmLabel, { variant: 'primary', type: 'submit', form: formId })],
  });
  input.select();
  await dialog.closed;
  return result;
}
