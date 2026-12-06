/**
 * Pure zoom math for the report image/visual lightbox. Kept free of React/DOM
 * so it can be unit-tested with `node --test` and reused by any overlay.
 */

export const MIN_ZOOM = 0.2;
export const MAX_ZOOM = 8;
export const ZOOM_STEP = 1.15;

/** Clamp a scale into the supported range; non-finite input falls back to 1. */
export function clampZoom(scale: number): number {
  if (!Number.isFinite(scale)) return 1;
  return Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, scale));
}

/** Multiply (in) or divide (out) by ZOOM_STEP, then clamp. */
export function stepZoom(current: number, direction: "in" | "out"): number {
  const base = clampZoom(current);
  const next = direction === "in" ? base * ZOOM_STEP : base / ZOOM_STEP;
  return clampZoom(next);
}

/** Toggle between fit (1x) and an enlarged 2x view. */
export function toggleZoom(current: number): number {
  return clampZoom(current > 1.05 ? 1 : 2);
}

/** Wheel deltas: scrolling up (deltaY < 0) zooms in, anything else zooms out. */
export function zoomFromWheel(current: number, deltaY: number): number {
  return stepZoom(current, deltaY < 0 ? "in" : "out");
}
