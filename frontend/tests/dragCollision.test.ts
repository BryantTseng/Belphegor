import test from "node:test";
import assert from "node:assert/strict";

import { pickDropHit } from "../src/dragCollision.ts";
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
