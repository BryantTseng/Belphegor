import test from "node:test";
import assert from "node:assert/strict";

import {
  moveActiveIndex,
  selectedOptionIndex,
  typeaheadIndex,
} from "../src/selectMenu.ts";
import type { SelectMenuOption } from "../src/selectMenu.ts";

const options: SelectMenuOption[] = [
  { id: "backlog", label: "Backlog" },
  { id: "todo", label: "To-Do", color: "red" },
  { id: "doing", label: "Doing" },
  { id: "done", label: "Done", title: "Completed" },
];

test("selectedOptionIndex finds the selected id", () => {
  assert.equal(selectedOptionIndex(options, "backlog"), 0);
  assert.equal(selectedOptionIndex(options, "doing"), 2);
  assert.equal(selectedOptionIndex(options, "done"), 3);
});

test("selectedOptionIndex returns -1 for a missing value or empty list", () => {
  assert.equal(selectedOptionIndex(options, "missing"), -1);
  assert.equal(selectedOptionIndex(options, ""), -1);
  assert.equal(selectedOptionIndex([], "anything"), -1);
});

test("selectedOptionIndex keeps the first duplicate match", () => {
  const duplicates: SelectMenuOption[] = [
    { id: "a", label: "Alpha" },
    { id: "a", label: "Alpha again" },
  ];
  assert.equal(selectedOptionIndex(duplicates, "a"), 0);
});

test("moveActiveIndex walks forward and backward", () => {
  assert.equal(moveActiveIndex(0, 1, 4), 1);
  assert.equal(moveActiveIndex(2, 1, 4), 3);
  assert.equal(moveActiveIndex(3, -1, 4), 2);
  assert.equal(moveActiveIndex(1, -4, 4), 1);
});

test("moveActiveIndex wraps around both ends", () => {
  assert.equal(moveActiveIndex(3, 1, 4), 0);
  assert.equal(moveActiveIndex(0, -1, 4), 3);
  assert.equal(moveActiveIndex(1, -5, 4), 0);
  assert.equal(moveActiveIndex(0, 6, 4), 2);
  assert.equal(moveActiveIndex(2, 42, 5), 4);
});

test("moveActiveIndex starts sensibly from no selection", () => {
  assert.equal(moveActiveIndex(-1, 1, 4), 0);
  assert.equal(moveActiveIndex(-1, -1, 4), 3);
  assert.equal(moveActiveIndex(-1, 0, 4), 0);
});

test("moveActiveIndex returns -1 for an empty list", () => {
  assert.equal(moveActiveIndex(0, 1, 0), -1);
  assert.equal(moveActiveIndex(-1, -1, 0), -1);
  assert.equal(moveActiveIndex(2, 3, -1), -1);
  assert.equal(moveActiveIndex(0, 1, 1), 0);
});

test("moveActiveIndex always lands in range", () => {
  for (let current = -1; current < 5; current += 1) {
    for (const delta of [-7, -1, 0, 1, 4, 13]) {
      const index = moveActiveIndex(current, delta, 5);
      assert.ok(index >= 0 && index < 5, `${current} + ${delta} => ${index}`);
    }
  }
});

test("typeaheadIndex matches case-insensitive prefixes after the current index", () => {
  assert.equal(typeaheadIndex(options, "d", -1), 2);
  assert.equal(typeaheadIndex(options, "D", -1), 2);
  assert.equal(typeaheadIndex(options, "do", -1), 2);
  assert.equal(typeaheadIndex(options, "DOING", -1), 2);
  assert.equal(typeaheadIndex(options, "to", -1), 1);
  assert.equal(typeaheadIndex(options, "done", -1), 3);
});

test("typeaheadIndex resumes after from and wraps around", () => {
  assert.equal(typeaheadIndex(options, "d", 2), 3);
  assert.equal(typeaheadIndex(options, "d", 3), 2);
  assert.equal(typeaheadIndex(options, "b", 7), 0);
  assert.equal(typeaheadIndex(options, "b", -1), 0);
});

test("typeaheadIndex returns -1 when nothing matches", () => {
  assert.equal(typeaheadIndex(options, "zzz", -1), -1);
  assert.equal(typeaheadIndex(options, "completed", -1), -1);
  assert.equal(typeaheadIndex(options, "", -1), -1);
  assert.equal(typeaheadIndex([], "d", -1), -1);
});
