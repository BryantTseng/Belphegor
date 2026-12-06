import test from "node:test";
import assert from "node:assert/strict";

import { buildNeedsByBoard, needsActionCount } from "../src/utils.ts";
import type { Card } from "../src/types.ts";

function card(listName: string): Pick<Card, "list_name"> {
  return { list_name: listName };
}

test("needsActionCount matches needs-action column names case-insensitively", () => {
  const cards = [
    card("Need Action"),
    card("needs action"),
    card("FLAGGED"),
    card("blocked"),
    card("Doing"),
    card("Done"),
    card("Backlog"),
    card(""),
  ];

  assert.equal(needsActionCount(cards), 4);
});

test("needsActionCount returns 0 for an empty card list", () => {
  assert.equal(needsActionCount([]), 0);
});

test("buildNeedsByBoard keeps only boards with needs and skips empty entries", () => {
  const needs = buildNeedsByBoard([
    { id: "alpha", cards: [card("Need Action"), card("Doing")] },
    null,
    undefined,
    { id: "beta", cards: [card("Done"), card("Backlog")] },
  ]);

  assert.deepEqual([...needs.entries()], [["alpha", 1]]);
});

test("buildNeedsByBoard counts boards independently", () => {
  const needs = buildNeedsByBoard([
    { id: "alpha", cards: [card("Need Action"), card("blocked"), card("To-Do")] },
    { id: "beta", cards: [card("FLAGGED")] },
  ]);

  assert.equal(needs.get("alpha"), 2);
  assert.equal(needs.get("beta"), 1);
  assert.equal(needs.get("missing"), undefined);
});
