/** On/off switch of the kit: a button with role="switch". */

export function createSwitch({ label, checked, onChange }: { label: string; checked: boolean; onChange: (on: boolean) => void }) {
  const el = document.createElement('button');
  el.type = 'button';
  el.className = 'ds-switch ds-switch--key';
  el.setAttribute('role', 'switch');
  el.setAttribute('aria-label', label);
  el.innerHTML = '<span class="ds-switch__thumb"></span>';
  const set = (on: boolean) => el.setAttribute('aria-checked', String(on));
  set(checked);
  el.addEventListener('click', () => {
    const next = el.getAttribute('aria-checked') !== 'true';
    set(next);
    onChange(next);
  });
  return {
    el,
    set,
    get checked() {
      return el.getAttribute('aria-checked') === 'true';
    },
  };
}
