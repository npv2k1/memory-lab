/** Block boxes as fractions of the page that is on screen. */
import type { BlockBox } from './types';

export type Fraction = { left: number; top: number; width: number; height: number; main?: boolean };

const SLACK = 0.01; // rounding of boxes and page sizes

/**
 * `shown` is the size of the picture on screen, in any unit. A box measured on a page of another shape, or
 * reaching outside its page, would be drawn in the wrong place, so it is left out.
 */
export function fractions(boxes: BlockBox[], shown: { width: number; height: number }): Fraction[] {
  return boxes.flatMap(({ l, t, r, b, width, height, main }) => {
    if (Math.abs((width * shown.height) / (height * shown.width) - 1) > 0.02) return [];
    const [left, top, right, bottom] = [l / width, t / height, r / width, b / height];
    if (!(left >= -SLACK && top >= -SLACK && right <= 1 + SLACK && bottom <= 1 + SLACK && right > left && bottom > top)) return [];
    const x = Math.max(0, left);
    const y = Math.max(0, top);
    return [{ left: x, top: y, width: Math.min(1, right) - x, height: Math.min(1, bottom) - y, main }];
  });
}

export function placeBox(el: HTMLElement, box: Fraction) {
  el.style.left = `${box.left * 100}%`;
  el.style.top = `${box.top * 100}%`;
  el.style.width = `${box.width * 100}%`;
  el.style.height = `${box.height * 100}%`;
}
