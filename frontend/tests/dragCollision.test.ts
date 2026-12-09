import test from "node:test";
import assert from "node:assert/strict";

import { boardCollisionDetection, pickDropHit } from "../src/dragCollision.ts";
import type { DropHit } from "../src/dragCollision.ts";

function hit(init: Omit<DropHit, "underPointer"> & { underPointer?: boolean }): DropHit {
  return { underPointer: false, ...init };
}

function over(top: number, bottom: number, pointerY: number): boolean {
  return pointerY >= top && pointerY <= bottom;
}

/**
 * An empty target lane (backlog) under the pointer, plus a source lane further
 * down whose closestCorners distance is smaller. This is the shape of the
 * reported bug: pointer-blind distance preferred the source.
 */
function emptyLaneHits(pointerY: number): DropHit[] {
  return [
    hit({
      id: "col:backlog",
      kind: "column",
      listId: "backlog",
      top: 120,
      bottom: 720,
      distance: 260,
      underPointer: over(120, 720, pointerY),
    }),
    hit({
      id: "col:todo",
      kind: "column",
      listId: "todo",
      top: 760,
      bottom: 1360,
      distance: 80,
      underPointer: over(760, 1360, pointerY),
    }),
  ];
}

function populatedLaneHits(pointerY: number): DropHit[] {
  return [
    hit({
      id: "a",
      kind: "card",
      listId: "todo",
      top: 240,
      bottom: 300,
      distance: 24,
      underPointer: over(240, 300, pointerY),
    }),
    hit({
      id: "b",
      kind: "card",
      listId: "todo",
      top: 320,
      bottom: 380,
      distance: 16,
      underPointer: over(320, 380, pointerY),
    }),
    hit({
      id: "c",
      kind: "card",
      listId: "todo",
      top: 400,
      bottom: 460,
      distance: 30,
      underPointer: over(400, 460, pointerY),
    }),
    hit({
      id: "col:todo",
      kind: "column",
      listId: "todo",
      top: 120,
      bottom: 820,
      distance: 140,
      underPointer: over(120, 820, pointerY),
    }),
  ];
}

test("empty lane: pointer on the header/placeholder band targets that lane", () => {
  const chosen = pickDropHit(emptyLaneHits(200), { x: 420, y: 200 });

  assert.equal(chosen?.id, "col:backlog");
  assert.equal(chosen?.kind, "column");
  assert.equal(chosen?.listId, "backlog");
});

test("empty lane: pointer in the lower part still targets that lane", () => {
  const chosen = pickDropHit(emptyLaneHits(640), { x: 420, y: 640 });

  assert.equal(chosen?.id, "col:backlog");
  assert.equal(chosen?.kind, "column");
});

test("populated lane: pointer on a card targets that card", () => {
  const chosen = pickDropHit(populatedLaneHits(270), { x: 420, y: 270 });

  assert.equal(chosen?.id, "a");
  assert.equal(chosen?.kind, "card");
  assert.equal(chosen?.listId, "todo");
});

test("populated lane: pointer in a gap between cards targets the nearest card", () => {
  const chosen = pickDropHit(populatedLaneHits(310), { x: 420, y: 310 });

  assert.equal(chosen?.id, "b");
  assert.equal(chosen?.kind, "card");
});

test("populated lane: pointer below the last card targets the column", () => {
  const chosen = pickDropHit(populatedLaneHits(700), { x: 420, y: 700 });

  assert.equal(chosen?.id, "col:todo");
  assert.equal(chosen?.kind, "column");
});

test("pointer in a lane other than the source lane targets that lane", () => {
  const hits: DropHit[] = [
    hit({ id: "col:todo", kind: "column", listId: "todo", top: 120, bottom: 700, distance: 48 }),
    hit({ id: "card-todo", kind: "card", listId: "todo", top: 240, bottom: 300, distance: 36 }),
    hit({
      id: "col:doing",
      kind: "column",
      listId: "doing",
      top: 740,
      bottom: 1320,
      distance: 28,
      underPointer: true,
    }),
    hit({
      id: "card-doing",
      kind: "card",
      listId: "doing",
      top: 820,
      bottom: 880,
      distance: 12,
      underPointer: true,
    }),
  ];

  const chosen = pickDropHit(hits, { x: 420, y: 850 });

  assert.equal(chosen?.id, "card-doing");
  assert.equal(chosen?.listId, "doing");
});

test("keyboard drag (no pointer): nearest card, else nearest column", () => {
  const cardsAndColumns: DropHit[] = [
    hit({ id: "col:l1", kind: "column", listId: "l1", top: 100, bottom: 800, distance: 40 }),
    hit({ id: "a", kind: "card", listId: "l1", top: 200, bottom: 260, distance: 90 }),
    hit({ id: "b", kind: "card", listId: "l1", top: 300, bottom: 360, distance: 25 }),
  ];
  assert.equal(pickDropHit(cardsAndColumns, null)?.id, "b");

  const columnsOnly: DropHit[] = [
    hit({ id: "col:l1", kind: "column", listId: "l1", top: 100, bottom: 800, distance: 60 }),
    hit({ id: "col:l2", kind: "column", listId: "l2", top: 820, bottom: 1400, distance: 10 }),
  ];
  assert.equal(pickDropHit(columnsOnly, null)?.id, "col:l2");
});

test("pointer inside no column returns null unless a card is under it", () => {
  const hits: DropHit[] = [
    hit({ id: "a", kind: "card", listId: "l1", top: 200, bottom: 260, distance: 5 }),
    hit({ id: "col:l1", kind: "column", listId: "l1", top: 100, bottom: 800, distance: 3 }),
  ];
  assert.equal(pickDropHit(hits, { x: 900, y: 900 }), null);

  hits.push(
    hit({ id: "b", kind: "card", listId: "l2", top: 200, bottom: 260, distance: 40, underPointer: true }),
  );
  assert.equal(pickDropHit(hits, { x: 900, y: 900 })?.id, "b");
});

test("two columns under the pointer: nearest wins, ties break by id", () => {
  const hits: DropHit[] = [
    hit({ id: "col:todo", kind: "column", listId: "todo", top: 100, bottom: 700, distance: 42, underPointer: true }),
    hit({ id: "col:doing", kind: "column", listId: "doing", top: 300, bottom: 900, distance: 12, underPointer: true }),
  ];
  assert.equal(pickDropHit(hits, { x: 420, y: 400 })?.id, "col:doing");

  const tied: DropHit[] = [
    hit({ id: "col:b", kind: "column", listId: "b", top: 100, bottom: 700, distance: 30, underPointer: true }),
    hit({ id: "col:a", kind: "column", listId: "a", top: 300, bottom: 900, distance: 30, underPointer: true }),
  ];
  assert.equal(pickDropHit(tied, { x: 420, y: 400 })?.id, "col:a");
});

/** Average distance between the corners of two rects, like dnd-kit closestCorners. */
function cornerDistance(
  a: { left: number; top: number; width: number; height: number },
  b: { left: number; top: number; width: number; height: number },
): number {
  const corners = (rect: typeof a) => [
    { x: rect.left, y: rect.top },
    { x: rect.left + rect.width, y: rect.top },
    { x: rect.left + rect.width, y: rect.top + rect.height },
    { x: rect.left, y: rect.top + rect.height },
  ];
  const ac = corners(a);
  const bc = corners(b);
  const sum = ac.reduce(
    (total, corner, index) => total + Math.hypot(corner.x - bc[index].x, corner.y - bc[index].y),
    0,
  );
  return sum / ac.length;
}

test("boardCollisionDetection: pointer on an empty lane beats corner distance", () => {
  const rect = (top: number, bottom: number, left: number, right: number) => ({
    top,
    bottom,
    left,
    right,
    width: right - left,
    height: bottom - top,
  });
  const rects = {
    backlog: rect(120, 720, 0, 280),
    todo: rect(120, 720, 300, 580),
    "card-1": rect(140, 320, 8, 272),
  };

  const backlogContainer = {
    id: "col:backlog",
    data: { current: { type: "column", listId: "backlog" } },
  };
  const todoContainer = {
    id: "col:todo",
    data: { current: { type: "column", listId: "todo" } },
  };
  const cardContainer = {
    id: "card-1",
    data: { current: { type: "card", listId: "backlog" } },
  };
  const droppableContainers = [backlogContainer, todoContainer, cardContainer];
  const droppableRects = new Map([
    ["col:backlog", rects.backlog],
    ["col:todo", rects.todo],
    ["card-1", rects["card-1"]],
  ]);
  const collisionRect = rects["card-1"];
  const args = {
    active: { id: "card-1" },
    collisionRect,
    droppableContainers,
    droppableRects,
    pointerCoordinates: { x: 440, y: 150 },
  };

  // The plain corner metric prefers the dragged card / source side of the board.
  const cornerDistances = [
    ["col:backlog", cornerDistance(collisionRect, rects.backlog)],
    ["col:todo", cornerDistance(collisionRect, rects.todo)],
    ["card-1", cornerDistance(collisionRect, rects["card-1"])],
  ] as const;
  const cornerNearest = cornerDistances.reduce((best, entry) =>
    entry[1] < best[1] ? entry : best,
  )[0];
  assert.notEqual(cornerNearest, "col:todo");

  // The pointer-aware strategy still lands on the empty lane under the pointer,
  // and returns the original Collision object (container identity preserved).
  const collisions = boardCollisionDetection(args as never);
  assert.ok(collisions.length > 0);
  assert.equal(collisions[0].id, "col:todo");
  assert.equal(collisions[0].data?.droppableContainer, todoContainer);

  // Keyboard drags have no pointer: the strategy must still return a hit.
  const keyboard = boardCollisionDetection({ ...args, pointerCoordinates: null } as never);
  assert.ok(keyboard.length > 0);
});
