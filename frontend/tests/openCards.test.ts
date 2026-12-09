import test from "node:test";
import assert from "node:assert/strict";

import { buildOpenByBoard, isBacklogColumn, openCardCount } from "../src/utils.ts";
import type { Card } from "../src/types.ts";

function card(listName: string, done?: boolean): Pick<Card, "done" | "list_name"> {
  return done === undefined ? { list_name: listName } : { list_name: listName, done };
}

test("isBacklogColumn matches backlog column names case-insensitively", () => {
  assert.equal(isBacklogColumn("Backlog"), true);
  assert.equal(isBacklogColumn("backlog"), true);
  assert.equal(isBacklogColumn("BACKLOG"), true);
  assert.equal(isBacklogColumn("Backlog (parked)"), true);
  assert.equal(isBacklogColumn("To-Do"), false);
  assert.equal(isBacklogColumn("Doing"), false);
  assert.equal(isBacklogColumn(""), false);
  assert.equal(isBacklogColumn(null), false);
  assert.equal(isBacklogColumn(undefined), false);
});

test("openCardCount excludes done cards and counts the rest", () => {
  const cards = [
    card("To-Do"),
    card("Doing"),
    card("Need Action"),
    card("Done", true),
    card("To-Do", true),
  ];

  assert.equal(openCardCount(cards), 3);
});

test("openCardCount excludes Backlog columns case-insensitively", () => {
  const cards = [
    card("Backlog"),
    card("backlog"),
    card("BACKLOG"),
    card("To-Do"),
  ];

  assert.equal(openCardCount(cards), 1);
});

test("openCardCount treats a missing done flag as open", () => {
  const cards = [card("To-Do"), { list_name: "Doing", done: undefined }];

  assert.equal(openCardCount(cards), 2);
});

test("openCardCount returns 0 for an empty card list", () => {
  assert.equal(openCardCount([]), 0);
});

test("openCardCount does not count a done card parked in Backlog", () => {
  assert.equal(openCardCount([card("Backlog", true)]), 0);
});

test("buildOpenByBoard omits zero-count boards and skips empty entries", () => {
  const open = buildOpenByBoard([
    { id: "alpha", cards: [card("To-Do"), card("Doing")] },
    null,
    undefined,
    { id: "beta", cards: [card("Done", true), card("Backlog")] },
  ]);

  assert.deepEqual([...open.entries()], [["alpha", 2]]);
});

test("buildOpenByBoard counts boards independently", () => {
  const open = buildOpenByBoard([
    { id: "alpha", cards: [card("To-Do"), card("Backlog"), card("Doing")] },
    { id: "beta", cards: [card("Need Action")] },
  ]);

  assert.equal(open.get("alpha"), 2);
  assert.equal(open.get("beta"), 1);
  assert.equal(open.get("missing"), undefined);
});

test("buildOpenByBoard returns a Map, also for an empty input", () => {
  const open = buildOpenByBoard([]);

  assert.ok(open instanceof Map);
  assert.equal(open.size, 0);
});
