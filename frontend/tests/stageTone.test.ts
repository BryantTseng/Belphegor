import test from "node:test";
import assert from "node:assert/strict";

import { STAGE_LABELS, normalizeStageName, stageKey } from "../src/stageTone.ts";

test("the active pipeline keeps its stage identity", () => {
  const expected: Record<string, string> = {
    Backlog: "backlog",
    "To-Do": "todo",
    Queue: "queue",
    Planning: "planning",
    "Need Action": "needs",
    Doing: "doing",
    Done: "done",
  };

  for (const [name, stage] of Object.entries(expected)) {
    assert.equal(stageKey(name), stage, `${name} should resolve to ${stage}`);
  }
});

test("Auditing and Flagged columns are retired and fall back to backlog", () => {
  for (const name of ["Auditing", "audit", "Flagged", "Flag", "Blocked", "audit-request"]) {
    assert.equal(stageKey(name), "backlog", `${name} should fall back to backlog`);
  }
  for (const retired of ["auditing", "flagged"]) {
    assert.equal(retired in STAGE_LABELS, false, `${retired} must not be a stage label`);
  }
});

test("closed columns stay Done regardless of their display name", () => {
  assert.equal(stageKey("Whatever", "closed"), "done");
});

test("aliases are case- and whitespace-insensitive", () => {
  assert.equal(normalizeStageName("  Need \t Action "), "need action");
  assert.equal(stageKey("  NEED   ACTION "), "needs");
  assert.equal(stageKey("in   progress"), "doing");
  assert.equal(stageKey("anything custom"), "backlog");
});
