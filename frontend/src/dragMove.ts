/**
 * Pure drag/drop ordering helpers for the native board. Kept free of React
 * imports so the node:test suite can import this module directly.
 *
 * Positions are sparse Planka-style sort keys: cards inside a list are ordered
 * by `position`, with midpoint insertion keeping neighbours stable. A computed
 * position is what lets the drag survive the post-drop board refetch without
 * the card jumping.
 */

import type { Card } from "./types";

/** Droppable column ids use this prefix (`col:<listId>`). */
export const COLUMN_DROP_PREFIX = "col:";

/** Gap used when appending after a card (matches Planka's default steps). */
export const POSITION_STEP = 65536;

export interface DropTarget {
  listId: string;
  /** Insertion index among the target list's cards, excluding the active card. */
  index: number;
}

function ensurePosition(value: number | null | undefined): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

/** Cards belonging to `listId`, preserving their current relative order. */
export function cardsInList(cards: Card[], listId: string): Card[] {
  return cards.filter((card) => card.list_id === listId);
}

/**
 * Map a dnd-kit `over` id onto a concrete list + insertion index.
 *
 * - `col:<id>` appends at the end of that list.
 * - A card id resolves to that card's list and its index among the list's
 *   cards with the active card removed.
 */
export function resolveDropTarget(
  overId: string | null | undefined,
  cards: Card[],
  activeId: string,
): DropTarget | null {
  if (!overId) return null;

  if (overId.startsWith(COLUMN_DROP_PREFIX)) {
    const listId = overId.slice(COLUMN_DROP_PREFIX.length);
    if (!listId) return null;
    const index = cards.filter((card) => card.list_id === listId && card.id !== activeId).length;
    return { listId, index };
  }

  if (overId === activeId) return null;
  const overCard = cards.find((card) => card.id === overId);
  if (!overCard) return null;

  const listId = overCard.list_id;
  const index = cards
    .filter((card) => card.list_id === listId && card.id !== activeId)
    .findIndex((card) => card.id === overId);

  return index >= 0 ? { listId, index } : null;
}

/**
 * Convert a resolved target index into an insertion slot for
 * `moveCardInList`, which operates on the list with the active card removed.
 *
 * Same-list moves follow dnd-kit's sortable semantics (`arrayMove`): dragging
 * downward inserts *after* the hovered card, upward *before* it. The resolver
 * index excludes the active card, so downward it is one short. Cross-list
 * moves insert at the resolved index unchanged.
 */
export function dropInsertionIndex(
  target: DropTarget,
  activeListId: string | null | undefined,
  originalIndex: number,
  targetLength: number,
): number {
  const sameList =
    activeListId != null && activeListId === target.listId && originalIndex >= 0;
  const raw =
    sameList && originalIndex <= target.index ? target.index + 1 : target.index;
  return Math.max(0, Math.min(raw, Math.max(0, targetLength)));
}

/**
 * Derive the insertion index from the *live* cache rather than the drag-start
 * snapshot.
 *
 * Cross-column drags leave the card exactly where dnd-kit's sortable preview
 * put it (see `onDragOver`), so the active card already sits in the target
 * list when the drop resolves. Using the snapshot here would treat the move as
 * cross-list and drop one slot above that preview. Reading the live list keeps
 * the same `arrayMove` adjustment as a normal in-place reorder.
 */
export function liveInsertionIndex(
  target: DropTarget,
  cards: Card[],
  activeId: string,
  targetLength: number,
): number {
  const live = cards.find((card) => card.id === activeId);
  if (!live) {
    // Active card missing from the cache: fall back to the resolved target,
    // which already accounts for the active card's absence.
    return Math.max(0, Math.min(target.index, Math.max(0, targetLength)));
  }
  const liveIndex = cardsInList(cards, live.list_id).findIndex(
    (card) => card.id === activeId,
  );
  return dropInsertionIndex(target, live.list_id, liveIndex, targetLength);
}

export interface CurrentInsertion {
  listId: string;
  /** Number of cards before the active card within its live list. */
  index: number;
}

/**
 * Report where the active card currently sits in the live cache. The `index`
 * counts the cards before it, which is also the slot it would occupy among the
 * same list with the active card removed — i.e. its "self-over" insertion
 * point.
 */
export function currentInsertionIndex(
  cards: Card[],
  activeId: string,
): CurrentInsertion | null {
  const live = cards.find((card) => card.id === activeId);
  if (!live) return null;
  const index = cardsInList(cards, live.list_id).findIndex(
    (card) => card.id === activeId,
  );
  return index >= 0 ? { listId: live.list_id, index } : null;
}

/**
 * Choose a sort key strictly between two neighbours. The result is always
 * finite and positive; a collided/backwards pair falls back to appending after
 * `prev` (or halving `next`) rather than producing an out-of-order key.
 */
export function positionBetween(
  prev?: number | null,
  next?: number | null,
): number {
  const before = ensurePosition(prev);
  const after = ensurePosition(next);

  if (before != null && after != null) {
    if (before < after) return before + (after - before) / 2;
    // Neighbours collided or arrived backwards: keep the result after `before`.
    return safeFallback(before, after);
  }
  if (before != null) return safeFallback(before, after);
  if (after != null) return after > 0 ? after / 2 : 1;
  return POSITION_STEP;
}

function safeFallback(before: number | null, after: number | null): number {
  const candidate =
    before != null ? before + POSITION_STEP : after != null && after > 0 ? after / 2 : 1;
  if (Number.isFinite(candidate) && candidate > 0) return candidate;
  return after != null && Number.isFinite(after) && after > 0 ? after / 2 : 1;
}

/**
 * Return a new array with `cardId` moved into `targetListId` at `targetIndex`
 * (index among the target list's cards without the active card). Only the
 * relative order of cards inside the target list changes; every other list
 * keeps its order and the input array is never mutated.
 */
export function moveCardInList(
  cards: Card[],
  cardId: string,
  targetListId: string,
  targetIndex: number,
  position: number,
  listName?: string,
): Card[] {
  const moving = cards.find((card) => card.id === cardId);
  if (!moving) return cards;

  const rest = cards.filter((card) => card.id !== cardId);
  const targetCards = rest.filter((card) => card.list_id === targetListId);
  const clamped = Math.max(0, Math.min(Math.trunc(targetIndex), targetCards.length));
  const resolvedName = listName ?? targetCards[0]?.list_name ?? moving.list_name;

  const placed: Card = {
    ...moving,
    list_id: targetListId,
    list_name: resolvedName,
    position,
  };

  if (targetCards.length === 0) return [...rest, placed];

  const insertAt =
    clamped === 0
      ? rest.indexOf(targetCards[0])
      : rest.indexOf(targetCards[clamped - 1]) + 1;

  return [...rest.slice(0, insertAt), placed, ...rest.slice(insertAt)];
}
