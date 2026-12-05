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
