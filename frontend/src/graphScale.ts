/**
 * Pure fit-to-container math for the agent graph. Kept free of React/DOM so it
 * can be unit-tested with `node --test` and reused by every graph view.
 */

export const MIN_GRAPH_SCALE = 0.4;
export const MAX_INLINE_SCALE = 1;
export const MAX_EXPANDED_SCALE = 1.5;
export const EXPANDED_PADDING = 32;

export interface FitScaleOptions {
  availableWidth: number;
  contentWidth: number;
  availableHeight?: number;
  contentHeight?: number;
  maxScale?: number;
  minScale?: number;
}

function isPositiveFinite(value: number): boolean {
  return Number.isFinite(value) && value > 0;
}

/**
 * Pick the largest scale that fits the content into the available box.
 *
 * - Inert/hidden containers (non-positive or non-finite dimensions) fall back
 *   to 1 so a later resize can take over without a bogus scale.
 * - Width-only mode (height omitted on either side) fits the width alone.
 * - Contain mode (both height values supplied) fits the tighter axis.
 * - The result is capped at `maxScale` and floored at `minScale`.
 */
export function fitScale({
  availableWidth,
  contentWidth,
  availableHeight,
  contentHeight,
  maxScale = MAX_INLINE_SCALE,
  minScale = MIN_GRAPH_SCALE,
}: FitScaleOptions): number {
  if (!isPositiveFinite(availableWidth) || !isPositiveFinite(contentWidth)) {
    return 1;
  }

  const containMode = availableHeight !== undefined && contentHeight !== undefined;

  if (containMode) {
    if (!isPositiveFinite(availableHeight) || !isPositiveFinite(contentHeight)) {
      return 1;
    }
  }

  const widthRatio = availableWidth / contentWidth;
  const ratio = containMode
    ? Math.min(widthRatio, availableHeight / contentHeight)
    : widthRatio;

  const capped = Math.min(ratio, maxScale);
  const scale = Math.max(minScale, capped);

  return Number.isFinite(scale) ? scale : 1;
}
