import test from "node:test";
import assert from "node:assert/strict";

import {
  POSITION_STEP,
  cardsInList,
  dropInsertionIndex,
  moveCardInList,
  planDrop,
  positionBetween,
  previewDropTarget,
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

test("planDrop plans a cross-list drop before the hovered card", () => {
  const cards = [card("a", "l1", 1), card("x", "l2", 1), card("y", "l2", 2)];
  const plan = planDrop(cards, "y", "a");
  assert.ok(plan);

  assert.deepEqual(plan, { listId: "l2", index: 1, position: 1.5, unchanged: false });

  // The plan applies verbatim through moveCardInList.
  const moved = moveCardInList(cards, "a", plan.listId, plan.index, plan.position, "L2");
  assert.deepEqual(ids(cardsInList(moved, "l1")), []);
  assert.deepEqual(ids(cardsInList(moved, "l2")), ["x", "a", "y"]);
});

test("planDrop appends onto an empty column surface", () => {
  const cards = [card("a", "l1", 1), card("b", "l1", 2)];
  const plan = planDrop(cards, "col:l3", "a");
  assert.ok(plan);

  assert.deepEqual(plan, {
    listId: "l3",
    index: 0,
    position: POSITION_STEP,
    unchanged: false,
  });

  const moved = moveCardInList(cards, "a", plan.listId, plan.index, plan.position, "L3");
  assert.deepEqual(ids(cardsInList(moved, "l3")), ["a"]);
  assert.deepEqual(ids(cardsInList(moved, "l1")), ["b"]);
});

test("planDrop appends onto a populated column surface", () => {
  const cards = [card("a", "l1", 1), card("x", "l2", 1), card("y", "l2", 2)];
  const plan = planDrop(cards, "col:l2", "a");
  assert.ok(plan);

  assert.deepEqual(plan, {
    listId: "l2",
    index: 2,
    position: 2 + POSITION_STEP,
    unchanged: false,
  });
  const moved = moveCardInList(cards, "a", plan.listId, plan.index, plan.position, "L2");
  assert.deepEqual(ids(cardsInList(moved, "l2")), ["x", "y", "a"]);
});

test("planDrop reorders downward inside a list (arrayMove semantics)", () => {
  const cards = [card("a", "l1", 1), card("b", "l1", 2), card("c", "l1", 3)];
  const plan = planDrop(cards, "c", "a");
  assert.ok(plan);

  // Hovering a lower card inserts *after* it: index 2, not 1.
  assert.deepEqual(plan, {
    listId: "l1",
    index: 2,
    position: 3 + POSITION_STEP,
    unchanged: false,
  });
  const moved = moveCardInList(cards, "a", plan.listId, plan.index, plan.position);
  assert.deepEqual(ids(cardsInList(moved, "l1")), ["b", "c", "a"]);
});

test("planDrop reorders upward inside a list before the hovered card", () => {
  const cards = [card("a", "l1", 1), card("b", "l1", 2), card("c", "l1", 3)];
  const plan = planDrop(cards, "a", "c");
  assert.ok(plan);

  assert.deepEqual(plan, { listId: "l1", index: 0, position: 0.5, unchanged: false });
  const moved = moveCardInList(cards, "c", plan.listId, plan.index, plan.position);
  assert.deepEqual(ids(cardsInList(moved, "l1")), ["c", "a", "b"]);
});

test("planDrop reports an unchanged drop on the card's own current slot", () => {
  const cards = [card("a", "l1", 1), card("b", "l1", 2), card("c", "l1", 3)];

  // C is already last: dropping on its own column surface appends to the same
  // slot, so callers must skip the cache write and the API move.
  const plan = planDrop(cards, "col:l1", "c");
  assert.ok(plan);
  assert.equal(plan.listId, "l1");
  assert.equal(plan.index, 2);
  assert.equal(plan.unchanged, true);

  // Same for the only card in a single-card list.
  const single = [card("solo", "l1", 1)];
  const soloPlan = planDrop(single, "col:l1", "solo");
  assert.ok(soloPlan);
  assert.equal(soloPlan.unchanged, true);
  assert.equal(soloPlan.index, 0);
});

test("planDrop returns null for self, missing and unknown over ids", () => {
  const cards = [card("a", "l1", 1), card("b", "l1", 2)];

  assert.equal(planDrop(cards, "a", "a"), null);
  assert.equal(planDrop(cards, null, "a"), null);
  assert.equal(planDrop(cards, undefined, "a"), null);
  assert.equal(planDrop(cards, "missing", "a"), null);
});

test("planDrop returns null when the active card is not in the base cards", () => {
  const cards = [card("b", "l1", 1)];

  assert.equal(planDrop(cards, "b", "a"), null);
});

test("planDrop never mutates the input cards", () => {
  const cards = [card("a", "l1", 1), card("b", "l1", 2), card("c", "l2", 1)];
  const before = structuredClone(cards);

  // Freezing would throw on any attempted mutation.
  for (const entry of cards) Object.freeze(entry);
  Object.freeze(cards);

  const plan = planDrop(cards, "c", "a");
  assert.ok(plan);

  assert.deepEqual(cards, before);
  assert.deepEqual(ids(cards), ["a", "b", "c"]);
});

test("planDrop is deterministic and idempotent across alternating over ids", () => {
  const cards = [card("a", "l1", 1), card("x", "l2", 1), card("y", "l2", 2)];

  const overX = planDrop(cards, "x", "a");
  const overY = planDrop(cards, "y", "a");
  const backToX = planDrop(cards, "x", "a");

  // Near a boundary dnd-kit can flip A -> B -> A; each resolution must match
  // the first one for that target (no drift from hover history).
  assert.deepEqual(backToX, overX);
  assert.deepEqual(planDrop(cards, "y", "a"), overY);
  assert.notDeepEqual(overX, overY);

  // The base array is untouched, so repeated drops are safe.
  assert.deepEqual(ids(cards), ["a", "x", "y"]);
});

test("previewDropTarget slots a cross-list card hover before the hovered card", () => {
  const cards = [
    card("a", "l1", 1),
    card("x", "l2", 1),
    card("y", "l2", 2),
    card("z", "l2", 3),
  ];

  assert.deepEqual(previewDropTarget("y", cards, "a", "l1"), { listId: "l2", index: 1 });
  assert.deepEqual(previewDropTarget("x", cards, "a", "l1"), { listId: "l2", index: 0 });
});

test("previewDropTarget ignores card hovers inside the active card's own list", () => {
  const cards = [card("a", "l1", 1), card("b", "l1", 2), card("c", "l1", 3)];

  // dnd-kit's verticalListSortingStrategy already animates same-list reorders.
  assert.equal(previewDropTarget("b", cards, "a", "l1"), null);
  assert.equal(previewDropTarget("c", cards, "a", "l1"), null);
});

test("previewDropTarget appends on a column surface excluding the active card", () => {
  const cards = [card("a", "l1", 1), card("x", "l2", 1), card("y", "l2", 2)];

  assert.deepEqual(previewDropTarget("col:l2", cards, "a", "l1"), { listId: "l2", index: 2 });
  assert.deepEqual(previewDropTarget("col:l3", cards, "a", "l1"), { listId: "l3", index: 0 });
  // The active card's own column still previews an append, minus the active card.
  assert.deepEqual(previewDropTarget("col:l1", cards, "a", "l1"), { listId: "l1", index: 0 });
});

test("previewDropTarget returns null for self, missing and unknown over ids", () => {
  const cards = [card("a", "l1", 1), card("b", "l1", 2)];

  assert.equal(previewDropTarget("a", cards, "a", "l1"), null);
  assert.equal(previewDropTarget(null, cards, "a", "l1"), null);
  assert.equal(previewDropTarget(undefined, cards, "a", "l1"), null);
  assert.equal(previewDropTarget("missing", cards, "a", "l1"), null);
  assert.equal(previewDropTarget("col:", cards, "a", "l1"), null);
});

test("previewDropTarget indexes the visible (filtered) cards only", () => {
  // `h` exists in the list but is hidden by a search/label filter.
  const full = [card("a", "l1", 1), card("h", "l1", 2), card("b", "l1", 3)];
  const visible = [card("a", "l1", 1), card("b", "l1", 3)];

  // Slots are counted against the rendered list, so the preview stays aligned.
  assert.deepEqual(previewDropTarget("b", visible, "x", "l2"), { listId: "l1", index: 1 });
  assert.deepEqual(previewDropTarget("col:l1", visible, "x", "l2"), { listId: "l1", index: 2 });
  // The unfiltered list would have reported a different (misaligned) index.
  assert.deepEqual(previewDropTarget("col:l1", full, "x", "l2"), { listId: "l1", index: 3 });
});

test("previewDropTarget is idempotent across alternating over ids", () => {
  const cards = [card("a", "l1", 1), card("x", "l2", 1), card("y", "l2", 2)];

  const overX = previewDropTarget("x", cards, "a", "l1");
  const overY = previewDropTarget("y", cards, "a", "l1");
  const backToX = previewDropTarget("x", cards, "a", "l1");

  // Near a boundary dnd-kit can flip A -> B -> A; each resolution must match
  // the first one for that target (no drift from hover history).
  assert.deepEqual(backToX, overX);
  assert.deepEqual(previewDropTarget("y", cards, "a", "l1"), overY);
  assert.notDeepEqual(overX, overY);
  assert.deepEqual(ids(cards), ["a", "x", "y"]);
});

test("previewDropTarget never mutates the input cards", () => {
  const cards = [card("a", "l1", 1), card("b", "l1", 2), card("c", "l2", 1)];
  const before = structuredClone(cards);

  // Freezing would throw on any attempted mutation.
  for (const entry of cards) Object.freeze(entry);
  Object.freeze(cards);

  assert.deepEqual(previewDropTarget("c", cards, "a", "l1"), { listId: "l2", index: 0 });
  assert.deepEqual(cards, before);
  assert.deepEqual(ids(cards), ["a", "b", "c"]);
});
