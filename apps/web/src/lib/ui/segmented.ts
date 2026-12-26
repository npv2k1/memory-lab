/** Segmented control: one choice out of a few, as a radio group. */

export type SegmentOption<T extends string> = { value: T; label: string; icon?: string }; // icon: SVG markup, label becomes its name

export function createSegmented<T extends string>({
  label,
  options,
  value,
  onChange,
}: {
  label: string;
  options: SegmentOption<T>[];
  value: T;
  onChange: (value: T) => void;
}) {
  const el = document.createElement('div');
  el.className = 'ds-segmented';
  el.setAttribute('role', 'radiogroup');
  el.setAttribute('aria-label', label);
  let current = value;

  const buttons = options.map((option) => {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'ds-segmented__item';
    button.setAttribute('role', 'radio');
    button.dataset.value = option.value;
    if (option.icon) {
      button.innerHTML = option.icon;
      button.setAttribute('aria-label', option.label);
    } else button.textContent = option.label;
    button.addEventListener('click', () => choose(option.value));
    el.append(button);
    return button;
  });

  function set(next: T) {
    current = next;
    for (const button of buttons) {
      const on = button.dataset.value === next;
      button.setAttribute('aria-checked', String(on));
      button.tabIndex = on ? 0 : -1;
    }
  }
  function choose(next: T) {
    if (next === current) return;
    set(next);
    onChange(next);
  }
  el.addEventListener('keydown', (ev) => {
    const step = ({ ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 } as Record<string, number>)[ev.key];
    if (!step) return;
    ev.preventDefault();
    const index = options.findIndex((o) => o.value === current);
    const next = (index + step + options.length) % options.length;
    choose(options[next].value);
    buttons[next].focus();
  });
  set(value);

  return {
    el,
    set,
    get value() {
      return current;
    },
  };
}
