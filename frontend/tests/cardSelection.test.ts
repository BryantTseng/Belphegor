import test from "node:test";
import assert from "node:assert/strict";

import { extendSelection, pruneSelection, toggleSelection } from "../src/cardSelection.ts";

const ordered = ["a", "b", "c", "d", "e"];

test("toggleSelection adds a missing id and removes a present one", () => {
  const empty = new Set<string>();

  const added = toggleSelection(empty, "b");
  assert.deepEqual([...added], ["b"]);
  // The input set is never mutated.
  assert.deepEqual([...empty], []);

  const removed = toggleSelection(new Set(["a", "b"]), "a");
  assert.deepEqual([...removed], ["b"]);
});

test("extendSelection adds the forward range from anchor to target", () => {
  const next = extendSelection(new Set(["a"]), ordered, "b", "d");
  assert.deepEqual([...next], ["a", "b", "c", "d"]);
});

test("extendSelection adds the backward range from anchor to target", () => {
  const next = extendSelection(new Set<string>(), ordered, "d", "b");
  assert.deepEqual([...next], ["b", "c", "d"]);
});

test("extendSelection keeps ids outside the range", () => {
  const before = new Set(["a", "e"]);
  const next = extendSelection(before, ordered, "b", "c");

  assert.deepEqual([...next], ["a", "e", "b", "c"]);
  assert.deepEqual([...before], ["a", "e"]);
});

test("extendSelection falls back to the target when the anchor is missing", () => {
  const before = new Set(["a"]);
  const next = extendSelection(before, ordered, "missing", "d");

  assert.deepEqual([...next], ["a", "d"]);
  // A null anchor means the same: add only the target.
  assert.deepEqual([...extendSelection(before, ordered, null, "d")], ["a", "d"]);
  // An unknown target only adds itself (nothing to bracket).
  assert.deepEqual([...extendSelection(before, ordered, "a", "missing")], ["a", "missing"]);
});

test("pruneSelection drops ids that no longer exist", () => {
  const pruned = pruneSelection(new Set(["a", "b", "c"]), ["a", "c"]);

  assert.deepEqual([...pruned], ["a", "c"]);
  assert.equal(pruned.has("b"), false);
});

test("pruneSelection returns the same reference when nothing is dropped", () => {
  const selected = new Set(["a", "c"]);
  assert.equal(pruneSelection(selected, ["a", "b", "c"]), selected);

  const empty = new Set<string>();
  assert.equal(pruneSelection(empty, ["a"]), empty);
});
