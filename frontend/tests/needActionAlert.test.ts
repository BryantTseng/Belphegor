import test from "node:test";
import assert from "node:assert/strict";

import {
  diffNeedsAction,
  diffNeedsActionBoards,
} from "../src/needActionAlert.ts";
import { isNeedsActionColumn } from "../src/utils.ts";

type TestCard = { id: string; list_name?: string | null };

function card(id: string, list_name?: string | null): TestCard {
  return list_name === undefined ? { id } : { id, list_name };
}

function needs(ids: string[]): Set<string> {
  return new Set(ids);
}

test("a cold start records the baseline without ringing", () => {
  const cards = [card("a", "Need Action"), card("b", "To-Do")];

  for (const previous of [null, undefined]) {
    const diff = diffNeedsAction(previous, cards);
    assert.deepEqual(diff.entered, []);
    assert.deepEqual(diff.left, []);
    assert.deepEqual(diff.next, needs(["a"]));
  }
});

test("a cold start per board is silent and still records that board", () => {
  const diff = diffNeedsActionBoards(new Map(), [
    { id: "b1", cards: [card("a", "Need Action")] },
    { id: "b2", cards: [] },
  ]);

  assert.deepEqual(diff.entered, []);
  assert.deepEqual([...diff.next.keys()], ["b1", "b2"]);
  assert.deepEqual(diff.next.get("b1"), needs(["a"]));
  assert.deepEqual(diff.next.get("b2"), needs([]));
});

test("unchanged and reordered cards stay silent", () => {
  const first = diffNeedsAction(null, [
    card("a", "Need Action"),
    card("b", "Flagged"),
    card("c", "To-Do"),
  ]);

  const second = diffNeedsAction(first.next, [
    card("c", "To-Do"),
    card("b", "Flagged"),
    card("a", "Needs Action"),
  ]);

  assert.deepEqual(second.entered, []);
  assert.deepEqual(second.left, []);
  assert.deepEqual(second.next, needs(["a", "b"]));
});

test("single and multiple arrivals are reported in card order", () => {
  const base = diffNeedsAction(null, [card("a", "Need Action")]);

  const single = diffNeedsAction(base.next, [
    card("a", "Need Action"),
    card("b", "Blocked"),
  ]);
  assert.deepEqual(single.entered, ["b"]);
  assert.deepEqual(single.left, []);

  const multiple = diffNeedsAction(base.next, [
    card("c", "Flagged"),
    card("a", "Need Action"),
    card("b", "Need Action"),
  ]);
  assert.deepEqual(multiple.entered, ["c", "b"]);
  assert.deepEqual(multiple.left, []);
});

test("leaving a needs-action column is reported and clears the baseline", () => {
  const base = diffNeedsAction(null, [
    card("a", "Need Action"),
    card("b", "To-Do"),
  ]);

  const leaving = diffNeedsAction(base.next, [
    card("a", "Doing"),
    card("b", "To-Do"),
  ]);

  assert.deepEqual(leaving.entered, []);
  assert.deepEqual(leaving.left, ["a"]);
  assert.deepEqual(leaving.next, needs([]));
});

test("a card leaving and then returning rings again on the second call", () => {
  const base = diffNeedsAction(null, [card("a", "Need Action")]);
  const left = diffNeedsAction(base.next, [card("a", "Doing")]);
  const returned = diffNeedsAction(left.next, [card("a", "Need Action")]);

  assert.deepEqual(left.entered, []);
  assert.deepEqual(left.left, ["a"]);
  assert.deepEqual(returned.entered, ["a"]);
  assert.deepEqual(returned.left, []);
});

test("moving between two needs-action columns is neither entered nor left", () => {
  const base = diffNeedsAction(null, [card("a", "🚩 Flagged")]);

  const moved = diffNeedsAction(base.next, [card("a", "Need Action")]);

  assert.deepEqual(moved.entered, []);
  assert.deepEqual(moved.left, []);
  assert.deepEqual(moved.next, needs(["a"]));
});

test("the column-name matrix matches isNeedsActionColumn", () => {
  const needsActionColumns = ["Need Action", "Needs Action", "🚩 Flagged", "Blocked"];
  const otherColumns = ["To-Do", "Doing", "Done"];

  for (const name of needsActionColumns) {
    assert.equal(isNeedsActionColumn(name), true, name);
    const diff = diffNeedsAction(needs([]), [card("a", name)]);
    assert.deepEqual(diff.entered, ["a"], name);
    assert.deepEqual(diff.next, needs(["a"]), name);
  }

  for (const name of [...otherColumns, null, ""]) {
    assert.equal(isNeedsActionColumn(name), false, String(name));
    const diff = diffNeedsAction(needs(["a"]), [card("a", name)]);
    assert.deepEqual(diff.entered, [], String(name));
    assert.deepEqual(diff.left, ["a"], String(name));
    assert.deepEqual(diff.next, needs([]), String(name));
  }

  // A missing list_name is not a needs-action column either.
  const missing = diffNeedsAction(needs(["a"]), [card("a")]);
  assert.deepEqual(missing.entered, []);
  assert.deepEqual(missing.left, ["a"]);
});

test("duplicate card ids collapse to one entered entry", () => {
  const diff = diffNeedsAction(needs([]), [
    card("a", "Need Action"),
    card("a", "Flagged"),
    card("a", "To-Do"),
    card("b", "Need Action"),
  ]);

  assert.deepEqual(diff.entered, ["a", "b"]);
  assert.deepEqual(diff.next, needs(["a", "b"]));
  assert.equal(diff.next.size, 2);
});

test("diffNeedsAction never mutates the baseline and returns a fresh Set", () => {
  const previous = needs(["a", "b"]);
  const snapshot = [...previous];
  const cards = [card("a", "Need Action"), card("b", "Need Action"), card("c", "Blocked")];

  const diff = diffNeedsAction(previous, cards);

  assert.deepEqual([...previous], snapshot);
  assert.notEqual(diff.next, previous);
  assert.ok(diff.next instanceof Set);

  // Mutating the returned baseline cannot leak into the old one.
  diff.next.add("zzz");
  assert.equal(previous.has("zzz"), false);
});

test("diffNeedsActionBoards returns a fresh Map and fresh Sets without mutating inputs", () => {
  const previous = new Map<string, Set<string>>([
    ["b1", needs(["a"])],
    ["gone", needs(["z"])],
  ]);
  const cards = [card("a", "Need Action"), card("b", "Blocked")];
  const boards = [{ id: "b1", cards }];

  const diff = diffNeedsActionBoards(previous, boards);

  assert.notEqual(diff.next, previous);
  assert.ok(diff.next instanceof Map);

  // Existing boards get a new Set, absent boards a copied baseline.
  assert.notEqual(diff.next.get("b1"), previous.get("b1"));
  assert.notEqual(diff.next.get("gone"), previous.get("gone"));
  assert.deepEqual(diff.next.get("gone"), needs(["z"]));

  // Inputs are untouched.
  assert.deepEqual(previous.get("b1"), needs(["a"]));
  assert.deepEqual(previous.get("gone"), needs(["z"]));
  assert.deepEqual(previous.size, 2);
  assert.deepEqual(cards.map((entry) => entry.id), ["a", "b"]);

  // Mutating an output baseline cannot leak into the input baseline.
  diff.next.get("b1")?.add("zzz");
  diff.next.get("gone")?.add("zzz");
  assert.equal(previous.get("b1")?.has("zzz"), false);
  assert.equal(previous.get("gone")?.has("zzz"), false);
});

test("multi-board: unseen boards are silent, seen boards report, absent baselines persist", () => {
  const previous = new Map<string, Set<string>>([
    ["b1", needs(["old"])],
    ["b9", needs(["keep"])],
  ]);
  const boards = [
    {
      id: "b1",
      cards: [card("old", "Need Action"), card("new", "Blocked")],
    },
    // First appearance: an arrival here must not ring.
    { id: "b2", cards: [card("x", "Need Action")] },
  ];

  const diff = diffNeedsActionBoards(previous, boards);

  assert.deepEqual(diff.entered, [{ boardId: "b1", cardIds: ["new"] }]);
  assert.deepEqual([...diff.next.keys()], ["b1", "b2", "b9"]);
  assert.deepEqual(diff.next.get("b1"), needs(["old", "new"]));
  assert.deepEqual(diff.next.get("b2"), needs(["x"]));
  // The board was absent from this pass, so its baseline survives as a copy.
  assert.deepEqual(diff.next.get("b9"), needs(["keep"]));
});

test("boards that arrive in the same pass produce one entry each, in board order", () => {
  const previous = new Map<string, Set<string>>([
    ["b1", needs([])],
    ["b2", needs([])],
    ["b3", needs([])],
  ]);
  const boards = [
    { id: "b2", cards: [card("y", "Need Action"), card("z", "Flagged")] },
    { id: "b1", cards: [card("x", "Blocked")] },
    { id: "b3", cards: [card("quiet", "To-Do")] },
  ];

  const diff = diffNeedsActionBoards(previous, boards);

  // One entry per board with arrivals; the hook rings exactly once for this.
  assert.deepEqual(diff.entered, [
    { boardId: "b2", cardIds: ["y", "z"] },
    { boardId: "b1", cardIds: ["x"] },
  ]);
  assert.deepEqual(diff.next.get("b3"), needs([]));
});
