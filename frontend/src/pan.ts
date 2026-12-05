/**
 * Board pan/scroll geometry and guards. Kept free of React imports so the
 * node:test suite can import this module directly.
 */

/** Elements that must never start a board pan gesture. */
export const PAN_EXEMPT_SELECTOR = [
  "a",
  "button",
  "input",
  "textarea",
  "select",
  "label",
  "[contenteditable='true']",
  "[role='button']",
  "[role='link']",
  "[role='checkbox']",
  ".kb-card",
  ".kb-drag-handle",
  "[data-no-pan]",
].join(", ");

/** Pointer travel (px) required before a press becomes a pan. */
export const PAN_THRESHOLD_PX = 5;

export interface BoardPanInit {
  button?: number;
  pointerType?: string;
  ctrlKey?: boolean;
  metaKey?: boolean;
}

/**
 * Whether a pointerdown on `target` may begin a board pan. Interactive
 * elements, touch pointers, non-primary buttons and modifier clicks are
 * rejected so cards, buttons, forms and links keep their native behaviour.
 */
export function canStartBoardPan(target: EventTarget | null, init: BoardPanInit = {}): boolean {
  const { button = 0, pointerType, ctrlKey = false, metaKey = false } = init;
  if (button !== 0 || pointerType === "touch" || ctrlKey || metaKey) return false;
  const closest = (target as { closest?: (selector: string) => unknown } | null)?.closest;
  if (typeof closest !== "function") return false;
  return closest.call(target, PAN_EXEMPT_SELECTOR) === null;
}

/** True once horizontal or vertical travel reaches the pan threshold. */
export function exceedsPanThreshold(
  dx: number,
  dy: number,
  threshold = PAN_THRESHOLD_PX,
): boolean {
  return Math.abs(dx) >= threshold || Math.abs(dy) >= threshold;
}
