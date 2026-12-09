/**
 * Pointer-aware collision detection for the native board.
 *
 * `closestCorners` is pointer-blind: it measures the average corner distance
 * between the (translated) active rect and every droppable. Dropping onto the
 * header + "Drop cards here" band of an EMPTY lane keeps the active rect closer
 * to its source column, so `over` stays on the source and `planDrop()` reports
 * `unchanged`. This strategy asks the pointer what it is actually over first,
 * and only breaks ties with corner distance.
 *
 * Kept free of React imports so the node:test suite can import it directly.
 */

import { closestCorners, pointerWithin, rectIntersection } from "@dnd-kit/core";
import type { Collision, CollisionDetection } from "@dnd-kit/core";
import { COLUMN_DROP_PREFIX } from "./dragMove.ts";

export interface DropHit {
  /** `col:<listId>` for a column, otherwise the card id. */
  id: string;
  /** Owning list id (the card's list, or the column's own list). */
  listId: string;
  kind: "card" | "column";
  /** True when the pointer is inside this droppable's rect. */
  underPointer: boolean;
  /** pointerWithin distance when hovered, else closestCorners distance. */
  distance: number;
  /** Droppable rect top (viewport px). */
  top: number;
  /** Droppable rect bottom (viewport px). */
  bottom: number;
}

function compareHits(a: DropHit, b: DropHit): number {
  if (a.distance !== b.distance) return a.distance - b.distance;
  if (a.id < b.id) return -1;
  if (a.id > b.id) return 1;
  return 0;
}

function nearest(hits: DropHit[]): DropHit | null {
  let best: DropHit | null = null;
  for (const hit of hits) {
    if (best === null || compareHits(hit, best) < 0) best = hit;
  }
  return best;
}

/**
 * Pure decision function (no DOM, unit-testable).
 *
 * - `pointer === null` (keyboard drag): nearest droppable overall by corner
 *   distance (dnd-kit `closestCorners` parity, so cards and lanes both stay
 *   reachable).
 * - Pointer inside a column: a card under the pointer wins; else below the
 *   column's last card the column wins (append); else the nearest card in that
 *   column wins; an empty column wins.
 * - Pointer inside no column: nearest hovered card, else `null`.
 */
export function pickDropHit(
  hits: DropHit[],
  pointer: { x: number; y: number } | null,
): DropHit | null {
  const cards = hits.filter((hit) => hit.kind === "card");

  if (!pointer) {
    return nearest(hits);
  }

  const hoveredColumns = hits.filter((hit) => hit.kind === "column" && hit.underPointer);
  if (hoveredColumns.length > 0) {
    const column = nearest(hoveredColumns);
    if (!column) return null;

    const columnCards = cards.filter((card) => card.listId === column.listId);

    // On a card: drop before/at it.
    const hoveredCard = nearest(columnCards.filter((card) => card.underPointer));
    if (hoveredCard) return hoveredCard;

    if (columnCards.length > 0) {
      // Below the last card: append to the end of the lane.
      const lastBottom = Math.max(...columnCards.map((card) => card.bottom));
      if (pointer.y > lastBottom) return column;

      // Gap between cards (or the header of a populated lane): nearest card.
      return nearest(columnCards);
    }

    // Empty lane, including the top placeholder band: target the column itself.
    return column;
  }

  return nearest(cards.filter((card) => card.underPointer));
}

interface CollisionEntry {
  id: string;
  value: number | undefined;
  collision: Collision;
}

function collisionEntries(collisions: Collision[]): CollisionEntry[] {
  return collisions.map((collision) => {
    const value = collision.data?.value;
    return {
      id: String(collision.id),
      value: typeof value === "number" ? value : undefined,
      collision,
    };
  });
}

/** dnd-kit collision strategy for the board. */
export const boardCollisionDetection: CollisionDetection = (args) => {
  const pointer = args.pointerCoordinates ?? null;

  const underPointer = new Map<string, number>();
  const closest = new Map<string, number>();
  const collisionsById = new Map<string, Collision>();

  for (const entry of collisionEntries(pointerWithin(args))) {
    underPointer.set(entry.id, entry.value ?? 0);
    if (!collisionsById.has(entry.id)) collisionsById.set(entry.id, entry.collision);
  }

  for (const entry of collisionEntries(closestCorners(args))) {
    if (entry.value !== undefined) closest.set(entry.id, entry.value);
    if (!collisionsById.has(entry.id)) collisionsById.set(entry.id, entry.collision);
  }

  const hits: DropHit[] = [];
  for (const container of args.droppableContainers) {
    const rect = args.droppableRects.get(container.id);
    if (!rect) continue; // disabled / unmeasured containers are not droppable

    const id = String(container.id);
    const meta = container.data.current as
      | { type?: string; listId?: string }
      | undefined;
    const isColumn = meta?.type === "column" || id.startsWith(COLUMN_DROP_PREFIX);
    const kind: DropHit["kind"] | null = isColumn
      ? "column"
      : meta?.type === "card"
        ? "card"
        : null;
    if (!kind) continue;

    const listId = meta?.listId ?? (isColumn ? id.slice(COLUMN_DROP_PREFIX.length) : "");
    if (!listId) continue;

    const pointerDistance = underPointer.get(id);
    hits.push({
      id,
      listId,
      kind,
      underPointer: pointerDistance !== undefined,
      distance: pointerDistance ?? closest.get(id) ?? Number.POSITIVE_INFINITY,
      top: rect.top,
      bottom: rect.bottom,
    });
  }

  const chosen = pickDropHit(hits, pointer);
  if (chosen) {
    const collision = collisionsById.get(chosen.id);
    if (collision) return [collision];
  }

  // No pointer hit at all (keyboard drag, pointer outside the board): keep
  // dnd-kit's own semantics.
  const intersected = rectIntersection(args);
  return intersected.length > 0 ? intersected : closestCorners(args);
};
