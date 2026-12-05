import test from "node:test";
import assert from "node:assert/strict";

import {
  POSITION_STEP,
  cardsInList,
  currentInsertionIndex,
  dropInsertionIndex,
  liveInsertionIndex,
  moveCardInList,
  positionBetween,
  resolveDropTarget,
} from "../src/dragMove.ts";
import type { Card } from "../src/types.ts";

function card(
  id: string,
  list_id: string,
  position: number | null = null,
  list_name = list_id.toUpperCase(),
): Card {
  return { id, title: id, list_id, list_name, position };
}

function ids(cards: Card[]): string[] {
  return cards.map((entry) => entry.id);
}

test("a column target appends and excludes the active card", () => {
  const cards = [card("a", "l1", 1), card("b", "l1", 2), card("c", "l2", 1)];

  assert.deepEqual(resolveDropTarget("col:l1", cards, "x"), { listId: "l1", index: 2 });
  assert.deepEqual(resolveDropTarget("col:l1", cards, "a"), { listId: "l1", index: 1 });
  assert.deepEqual(resolveDropTarget("col:empty", cards, "a"), { listId: "empty", index: 0 });
});

test("a card target resolves its list and insertion index", () => {
  const cards = [
    card("a", "l1", 1),
    card("b", "l1", 2),
    card("c", "l1", 3),
    card("x", "l2", 1),
  ];

  // Card before the active card.
  assert.deepEqual(resolveDropTarget("a", cards, "c"), { listId: "l1", index: 0 });
  // Card after the active card.
  assert.deepEqual(resolveDropTarget("c", cards, "a"), { listId: "l1", index: 1 });
  // Card in another list.
  assert.deepEqual(resolveDropTarget("x", cards, "a"), { listId: "l2", index: 0 });
});

test("missing, unknown and self targets resolve to null", () => {
  const cards = [card("a", "l1", 1)];

  assert.equal(resolveDropTarget(null, cards, "a"), null);
  assert.equal(resolveDropTarget(undefined, cards, "a"), null);
  assert.equal(resolveDropTarget("missing", cards, "a"), null);
  assert.equal(resolveDropTarget("a", cards, "a"), null);
  assert.equal(resolveDropTarget("col:", cards, "a"), null);
});

test("positionBetween handles top, middle, bottom and empty slots", () => {
  // Top of a list: only the next key exists.
  assert.equal(positionBetween(null, 65536), 32768);
  assert.equal(positionBetween(undefined, 100), 50);
  // Middle: midpoint between neighbours.
  assert.equal(positionBetween(100, 200), 150);
  // Bottom: only the previous key exists.
  assert.equal(positionBetween(200, null), 200 + POSITION_STEP);
  assert.equal(positionBetween(200, undefined), 200 + POSITION_STEP);
  // Empty list.
  assert.equal(positionBetween(null, null), POSITION_STEP);
  assert.equal(positionBetween(undefined, undefined), POSITION_STEP);
  // A zero/negative next key still yields a finite positive key.
  assert.equal(positionBetween(null, 0), 1);
  assert.equal(positionBetween(null, -50), 1);
});

test("positionBetween falls back monotonically on collided neighbours", () => {
  const equal = positionBetween(500, 500);
  assert.ok(Number.isFinite(equal));
  assert.ok(equal > 500);

  const backwards = positionBetween(500, 400);
  assert.ok(Number.isFinite(backwards));
  assert.ok(backwards > 500);

  // Non-finite neighbours are treated as missing.
  assert.equal(positionBetween(Number.NaN, 100), 50);
  assert.equal(positionBetween(100, Number.POSITIVE_INFINITY), 100 + POSITION_STEP);
});

test("moveCardInList inserts inside an empty target list", () => {
  const cards = [card("a", "l1", 1), card("b", "l1", 2)];
  const moved = moveCardInList(cards, "a", "l3", 0, 100, "Three");

  assert.deepEqual(ids(moved), ["b", "a"]);
  assert.deepEqual(ids(cardsInList(moved, "l3")), ["a"]);
  assert.equal(moved[1].list_id, "l3");
  assert.equal(moved[1].list_name, "Three");
  assert.equal(moved[1].position, 100);
});

test("moveCardInList inserts at an exact cross-column index", () => {
  const cards = [
    card("a", "l1", 1),
    card("b", "l1", 2),
    card("x", "l2", 1),
    card("y", "l2", 2),
  ];
  const moved = moveCardInList(cards, "a", "l2", 1, 150, "Two");

  assert.deepEqual(ids(moved), ["b", "x", "a", "y"]);
  assert.deepEqual(ids(cardsInList(moved, "l1")), ["b"]);
  assert.deepEqual(ids(cardsInList(moved, "l2")), ["x", "a", "y"]);
  assert.equal(moved[2].list_id, "l2");
  assert.equal(moved[2].list_name, "Two");
  assert.equal(moved[2].position, 150);
});

test("moveCardInList reorders upward inside the same list", () => {
  const cards = [card("a", "l1", 1), card("b", "l1", 2), card("c", "l1", 3)];
  const moved = moveCardInList(cards, "c", "l1", 0, 0);

  assert.deepEqual(ids(moved), ["c", "a", "b"]);
  assert.equal(moved[0].position, 0);
  assert.equal(moved[0].list_name, "L1");
});

test("moveCardInList reorders downward inside the same list", () => {
  const cards = [card("a", "l1", 1), card("b", "l1", 2), card("c", "l1", 3)];
  const moved = moveCardInList(cards, "a", "l1", 1, 150);

  assert.deepEqual(ids(moved), ["b", "a", "c"]);
  // The input array is never mutated.
  assert.deepEqual(ids(cards), ["a", "b", "c"]);
});

test("moveCardInList appends when the index is past the end", () => {
  const cards = [card("a", "l1", 1), card("b", "l1", 2), card("c", "l1", 3)];
  const moved = moveCardInList(cards, "a", "l1", 99, 900);

  assert.deepEqual(ids(moved), ["b", "c", "a"]);
});

test("dropInsertionIndex mirrors arrayMove for same-list drags", () => {
  // Drag B (index 1) down over C: insert after C.
  assert.equal(dropInsertionIndex({ listId: "l1", index: 1 }, "l1", 1, 2), 2);
  // Drag C (index 2) up over A: insert before A.
  assert.equal(dropInsertionIndex({ listId: "l1", index: 0 }, "l1", 2, 2), 0);
  // Cross-list insertion keeps the resolved (before-over) index.
  assert.equal(dropInsertionIndex({ listId: "l2", index: 1 }, "l1", 0, 2), 1);
  // Dropping on the column surface appends within the target list.
  assert.equal(dropInsertionIndex({ listId: "l1", index: 2 }, "l1", 2, 2), 2);
  // Out-of-range indexes clamp to the list length.
  assert.equal(dropInsertionIndex({ listId: "l2", index: 5 }, "l1", 0, 2), 2);
});

test("moveCardInList preserves other lists' relative order", () => {
  const cards = [
    card("a", "l1", 1),
    card("b", "l2", 1),
    card("c", "l1", 2),
    card("d", "l3", 1),
    card("e", "l2", 2),
  ];
  const moved = moveCardInList(cards, "c", "l3", 1, 200);

  assert.deepEqual(ids(cardsInList(moved, "l1")), ["a"]);
  assert.deepEqual(ids(cardsInList(moved, "l2")), ["b", "e"]);
  assert.deepEqual(ids(cardsInList(moved, "l3")), ["d", "c"]);
});

test("a computed same-column drop lands after the hovered card", () => {
  const cards = [card("a", "l1", 1), card("b", "l1", 2), card("c", "l1", 3)];
  const target = resolveDropTarget("c", cards, "b");
  assert.ok(target);
  const targetCards = cardsInList(cards, "l1").filter((entry) => entry.id !== "b");
  const dropIndex = dropInsertionIndex(target, "l1", 1, targetCards.length);
  const moved = moveCardInList(
    cards,
    "b",
    "l1",
    dropIndex,
    positionBetween(
      targetCards[dropIndex - 1]?.position ?? null,
      targetCards[dropIndex]?.position ?? null,
    ),
  );

  assert.deepEqual(ids(moved), ["a", "c", "b"]);
});

test("a computed cross-column drop lands before the hovered card", () => {
  const cards = [card("a", "l1", 1), card("x", "l2", 1), card("y", "l2", 2)];
  const target = resolveDropTarget("y", cards, "a");
  assert.ok(target);
  const targetCards = cardsInList(cards, "l2").filter((entry) => entry.id !== "a");
  const dropIndex = dropInsertionIndex(target, "l1", 0, targetCards.length);
  const position = positionBetween(
    targetCards[dropIndex - 1]?.position ?? null,
    targetCards[dropIndex]?.position ?? null,
  );
  const moved = moveCardInList(cards, "a", "l2", dropIndex, position, "Two");

  assert.deepEqual(ids(cardsInList(moved, "l1")), []);
  assert.deepEqual(ids(cardsInList(moved, "l2")), ["x", "a", "y"]);
  assert.equal(moved.find((entry) => entry.id === "a")?.position, 1.5);
});

test("cardsInList filters without mutating and keeps order", () => {
  const cards = [card("a", "l1", 1), card("b", "l2", 1), card("c", "l1", 2)];
  const list = cardsInList(cards, "l1");

  assert.deepEqual(ids(list), ["a", "c"]);
  assert.notEqual(list, cards);
});

test("liveInsertionIndex follows a cross-column preview when dropping down", () => {
  // onDragOver already moved A into the target list, before Y:
  // [X, A, Y, Z]. The snapshot would still say A lives in another list.
  const preview = [
    card("X", "l2", 1),
    card("A", "l2", 1.5, "Two"),
    card("Y", "l2", 2),
    card("Z", "l2", 3),
  ];
  const target = resolveDropTarget("Z", preview, "A");
  assert.ok(target);
  const targetCards = cardsInList(preview, target.listId).filter(
    (entry) => entry.id !== "A",
  );

  const dropIndex = liveInsertionIndex(target, preview, "A", targetCards.length);

  // Must land after Z, matching dnd-kit's arrayMove preview, not one slot above.
  assert.equal(dropIndex, 3);
  const moved = moveCardInList(preview, "A", target.listId, dropIndex, 4, "Two");
  assert.deepEqual(ids(cardsInList(moved, "l2")), ["X", "Y", "Z", "A"]);
});

test("liveInsertionIndex inserts before the hovered card when moving up", () => {
  // Same preview: A sits between X and Y.
  const preview = [
    card("X", "l2", 1),
    card("A", "l2", 1.5, "Two"),
    card("Y", "l2", 2),
    card("Z", "l2", 3),
  ];
  const target = resolveDropTarget("X", preview, "A");
  assert.ok(target);
  const targetCards = cardsInList(preview, target.listId).filter(
    (entry) => entry.id !== "A",
  );

  const dropIndex = liveInsertionIndex(target, preview, "A", targetCards.length);

  // Dragging upward over X inserts before it.
  assert.equal(dropIndex, 0);
  const moved = moveCardInList(preview, "A", target.listId, dropIndex, 0.5, "Two");
  assert.deepEqual(ids(cardsInList(moved, "l2")), ["A", "X", "Y", "Z"]);
});

test("liveInsertionIndex falls back to the target index when the active card is absent", () => {
  const cards = [card("X", "l2", 1), card("Y", "l2", 2)];

  assert.equal(liveInsertionIndex({ listId: "l2", index: 1 }, cards, "missing", 2), 1);
  // Out-of-range fallbacks still clamp to the target length.
  assert.equal(liveInsertionIndex({ listId: "l2", index: 9 }, cards, "missing", 2), 2);
});

test("currentInsertionIndex reports the self-over slot with no movement", () => {
  const cards = [card("X", "l2", 1), card("A", "l2", 2), card("Y", "l2", 3)];

  assert.deepEqual(currentInsertionIndex(cards, "A"), { listId: "l2", index: 1 });
  // The index counts the cards before the active card, which is the same slot
  // among the list with the active card removed (a no-op self drop).
  const withoutActive = cardsInList(cards, "l2").filter((entry) => entry.id !== "A");
  assert.equal(withoutActive[1 - 1].id, "X");
  assert.equal(withoutActive[1].id, "Y");
});

test("currentInsertionIndex follows a cross-column preview on self drop", () => {
  // A started in l1 but onDragOver previewed it into l2 between X and Y.
  const preview = [
    card("X", "l2", 1),
    card("A", "l2", 1.5, "Two"),
    card("Y", "l2", 2),
    card("Z", "l2", 3),
  ];
  const snapshot = [card("A", "l1", 1), card("B", "l1", 2)];

  assert.deepEqual(currentInsertionIndex(preview, "A"), { listId: "l2", index: 1 });
  // Compared with the snapshot this is a change, so the self-over branch must
  // commit the preview rather than roll it back.
  assert.notDeepEqual(currentInsertionIndex(preview, "A"), currentInsertionIndex(snapshot, "A"));
});

test("currentInsertionIndex returns to the original slot after moving back", () => {
  const snapshot = [card("A", "l1", 1), card("B", "l1", 2)];
  const movedBack = [card("A", "l1", 1), card("B", "l1", 2)];

  assert.deepEqual(currentInsertionIndex(movedBack, "A"), { listId: "l1", index: 0 });
  assert.deepEqual(currentInsertionIndex(movedBack, "A"), currentInsertionIndex(snapshot, "A"));
});

test("currentInsertionIndex returns null when the active card is gone", () => {
  assert.equal(currentInsertionIndex([card("B", "l1", 1)], "A"), null);
});
