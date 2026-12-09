/**
 * Pure drag/drop ordering helpers for the native board. Kept free of React
 * imports so the node:test suite can import this module directly.
 *
 * Positions are sparse sort keys: cards inside a list are ordered
 * by `position`, with midpoint insertion keeping neighbours stable. A computed
 * position is what lets the drag survive the post-drop board refetch without
 * the card jumping.
 */

import type { Card } from "./types";

/** Droppable column ids use this prefix (`col:<listId>`). */
export const COLUMN_DROP_PREFIX = "col:";

/** Gap used when appending after a card (matches the board's default steps). */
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

export interface DropPreview {
  listId: string;
  /** Insertion index among the visible target cards, excluding the active card. */
  index: number;
}

/**
 * Resolve a hover target into a visual preview slot.
 *
 * Hovering only moves a CSS slot around; nothing in the cache or the
 * SortableContexts changes, so dnd-kit's own same-list sorting stays the only
 * thing moving real cards mid-drag.
 *
 * - Column surface (`col:<id>`): append at the end of that list.
 * - Card in another list: insert before that card.
 * - Card in the active card's own list: null (dnd-kit already previews same-list reorders).
 * - Self / unknown ids: null.
 * `visibleCards` must be the rendered (filtered) cards so search/label filters keep the slot aligned.
 */
export function previewDropTarget(
  overId: string | null | undefined,
  visibleCards: Card[],
  activeId: string,
  activeListId: string | null | undefined,
): DropPreview | null {
  if (!overId || overId === activeId) return null;

  if (overId.startsWith(COLUMN_DROP_PREFIX)) {
    const listId = overId.slice(COLUMN_DROP_PREFIX.length);
    if (!listId) return null;
    const index = visibleCards.filter(
      (card) => card.list_id === listId && card.id !== activeId,
    ).length;
    return { listId, index };
  }

  const overCard = visibleCards.find((card) => card.id === overId);
  if (!overCard) return null;
  // Same-list hovers are already animated by verticalListSortingStrategy.
  if (activeListId != null && overCard.list_id === activeListId) return null;

  const index = visibleCards
    .filter((card) => card.list_id === overCard.list_id && card.id !== activeId)
    .findIndex((card) => card.id === overCard.id);
  return index >= 0 ? { listId: overCard.list_id, index } : null;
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

export interface PlannedDrop {
  listId: string;
  /** Insertion index among the target list's cards, excluding the active card. */
  index: number;
  /** Sort key for the final slot, between the neighbouring cards. */
  position: number;
  /** True when the drop resolves to the card's existing list + slot. */
  unchanged: boolean;
}

/**
 * Resolve a drop to its final placement using the drag-start snapshot.
 *
 * Called once on drop (never on hover): `onDragOver` must not re-parent the
 * active card in the cache, because dnd-kit's `useDerivedTransform` measures the
 * overlay against the live tree and an oscillating `over` target near a boundary
 * would setState in a loop until React throws error #185.
 *
 * The input array is never mutated. `overId` may be a card id or a
 * `col:<listId>` column surface; self/unknown ids resolve to `null`.
 */
export function planDrop(
  cards: Card[],
  overId: string | null | undefined,
  activeId: string,
): PlannedDrop | null {
  const target = resolveDropTarget(overId, cards, activeId);
  if (!target) return null;

  const active = cards.find((card) => card.id === activeId);
  if (!active) return null;

  const originalIndex = cardsInList(cards, active.list_id).findIndex(
    (card) => card.id === activeId,
  );
  const targetCards = cardsInList(cards, target.listId).filter(
    (card) => card.id !== activeId,
  );
  const index = dropInsertionIndex(
    target,
    active.list_id,
    originalIndex,
    targetCards.length,
  );
  const unchanged = active.list_id === target.listId && originalIndex === index;
  const position = positionBetween(
    targetCards[index - 1]?.position ?? null,
    targetCards[index]?.position ?? null,
  );

  return { listId: target.listId, index, position, unchanged };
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
