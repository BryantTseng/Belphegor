/**
 * Hover-preview geometry for the card drawer's floating transcript. Kept free
 * of React imports so the node:test suite can import this module directly.
 */

/** How long the preview lingers after the pointer leaves both zones. */
export const PREVIEW_CLOSE_DELAY_MS = 200;

/** Extra margin around the node/popover that keeps the preview open. */
export const PREVIEW_GRACE_PX = 24;

export interface RectLike {
  left: number;
  top: number;
  right: number;
  bottom: number;
}

export interface Point {
  x: number;
  y: number;
}

/**
 * Euclidean distance from a point to a rect. Returns 0 when the point is
 * inside or on the edge of the rect.
 */
export function distanceToRect(rect: RectLike, x: number, y: number): number {
  const dx = Math.max(rect.left - x, 0, x - rect.right);
  const dy = Math.max(rect.top - y, 0, y - rect.bottom);
  return Math.hypot(dx, dy);
}

/**
 * Whether a pointer is close enough to the anchor node or the open preview to
 * keep the transcript preview alive. The seam between the two rects and a
 * small grace margin around each count as "near".
 */
export function isPointerNearPreview(
  anchor: RectLike,
  popover: RectLike | null | undefined,
  point: Point,
  gracePx = PREVIEW_GRACE_PX,
): boolean {
  if (distanceToRect(anchor, point.x, point.y) <= gracePx) return true;
  if (!popover) return false;
  return distanceToRect(popover, point.x, point.y) <= gracePx;
}

/** Which side of the hovered node the preview is placed on. */
export type PreviewSide = "right" | "bottom" | "top" | "left";

export interface PreviewSize {
  width: number;
  height: number;
  minHeight?: number;
}

export interface PreviewPlacement {
  left: number;
  top: number;
  side: PreviewSide;
  maxHeight: number;
}

const DEFAULT_PREVIEW_GAP = 10;
const DEFAULT_PREVIEW_MARGIN = 8;
const DEFAULT_PREVIEW_MIN_HEIGHT = 180;

/** Clamp `value` into [min, max]; when the range is empty prefer `min`. */
function clamp(value: number, min: number, max: number): number {
  if (max < min) return min;
  return Math.min(Math.max(value, min), max);
}

/** Intersection of two rects; a disjoint pair collapses to a zero-size rect. */
function intersect(a: RectLike, b: RectLike): RectLike {
  return {
    left: Math.max(a.left, b.left),
    top: Math.max(a.top, b.top),
    right: Math.min(a.right, b.right),
    bottom: Math.min(a.bottom, b.bottom),
  };
}

/**
 * Choose where to place the floating transcript preview for a hovered graph
 * node. Preference order: right of the node, then below, then above, and only
 * as a last resort to the left (where it would cover the graph). The result is
 * always clamped inside the container formed by the viewport and an optional
 * drawer `bounds` rect, minus a margin.
 *
 * Pure geometry: no React or DOM access, so node:test can import it directly.
 */
export function placePreview(
  anchor: RectLike,
  viewport: RectLike,
  bounds: RectLike | null | undefined,
  size: PreviewSize,
  opts?: { gap?: number; margin?: number },
): PreviewPlacement {
  const gap = opts?.gap ?? DEFAULT_PREVIEW_GAP;
  const margin = opts?.margin ?? DEFAULT_PREVIEW_MARGIN;
  const minHeight = size.minHeight ?? DEFAULT_PREVIEW_MIN_HEIGHT;
  const width = Number.isFinite(size.width) ? Math.max(0, size.width) : 0;
  const height =
    Number.isFinite(size.height) && size.height > 0 ? size.height : minHeight;

  const base = bounds ? intersect(viewport, bounds) : viewport;
  // Guard against a disjoint bounds rect so the clamps stay sane.
  const container: RectLike = {
    left: base.left,
    top: base.top,
    right: Math.max(base.left, base.right),
    bottom: Math.max(base.top, base.bottom),
  };

  const minLeft = container.left + margin;
  const maxLeft = container.right - margin - width;
  const minTop = container.top + margin;
  const clampLeft = (value: number) => clamp(value, minLeft, maxLeft);

  // Vertical position for the right/left placements: keep the whole preview
  // (or at least minHeight) above the container's bottom edge.
  const anchoredTop = () => {
    const highest = container.bottom - margin - Math.max(height, minHeight);
    return clamp(anchor.top, minTop, Math.max(minTop, highest));
  };

  const availableHeight = (top: number) => container.bottom - margin - top;

  // 1. Preferred: to the right of the node.
  if (anchor.right + gap + width <= container.right - margin) {
    const top = anchoredTop();
    return {
      left: clampLeft(anchor.right + gap),
      top,
      side: "right",
      maxHeight: Math.max(0, availableHeight(top)),
    };
  }

  // 2. Below the node, when at least the minimum height fits.
  if (anchor.bottom + gap + minHeight <= container.bottom - margin) {
    const top = anchor.bottom + gap;
    return {
      left: clampLeft(anchor.left),
      top,
      side: "bottom",
      maxHeight: Math.max(minHeight, availableHeight(top)),
    };
  }

  // 3. Above the node, when the full preview fits there.
  if (anchor.top - gap - height >= container.top + margin) {
    let top = anchor.top - gap - height;
    let maxHeight = availableHeight(top);
    // Keep at least minHeight visible when the container can afford it.
    if (maxHeight < minHeight) {
      const limit = container.bottom - margin - minHeight;
      if (limit >= minTop) {
        top = Math.min(top, limit);
        maxHeight = availableHeight(top);
      }
    }
    return {
      left: clampLeft(anchor.left),
      top,
      side: "top",
      maxHeight: Math.max(0, maxHeight),
    };
  }

  // 4. Last resort: to the left of the node, clamped into the container.
  const top = anchoredTop();
  return {
    left: clampLeft(anchor.left - gap - width),
    top,
    side: "left",
    maxHeight: Math.max(minHeight, availableHeight(top)),
  };
}
