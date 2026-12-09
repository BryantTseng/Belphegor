import test from "node:test";
import assert from "node:assert/strict";

import { canDeleteCard, deleteCardPrompt } from "../src/cardDelete.ts";

test("canDeleteCard allows an idle card", () => {
  assert.equal(canDeleteCard({ tone: "idle", kind: null }), true);
});

test("canDeleteCard allows a queued card (the bridge drains it)", () => {
  assert.equal(canDeleteCard({ tone: "queued", kind: "queued" }), true);
});

test("canDeleteCard allows a finished card", () => {
  assert.equal(canDeleteCard({ tone: "ok", kind: null }), true);
});

test("canDeleteCard refuses a live run or plan turn", () => {
  assert.equal(canDeleteCard({ tone: "live", kind: "run" }), false);
  assert.equal(canDeleteCard({ tone: "live", kind: "plan" }), false);
});

test("canDeleteCard refuses an audit, even if its tone is not live", () => {
  assert.equal(canDeleteCard({ tone: "live", kind: "audit" }), false);
  assert.equal(canDeleteCard({ tone: "idle", kind: "audit" }), false);
});

test("canDeleteCard treats a missing status as idle", () => {
  assert.equal(canDeleteCard(null), true);
  assert.equal(canDeleteCard(undefined), true);
});

test("deleteCardPrompt names the card and explains what is removed", () => {
  const prompt = deleteCardPrompt("Fix the flaky test");
  assert.equal(prompt.heading, 'Delete "Fix the flaky test"?');
  assert.equal(prompt.confirm, "Delete card");
  for (const word of [
    "comments",
    "attachments",
    "reports",
    "run history",
    "task workspace",
    "cannot be undone",
  ]) {
    assert.ok(prompt.body.includes(word), `body should mention ${word}`);
  }
});

test("deleteCardPrompt trims the title", () => {
  assert.equal(deleteCardPrompt("  Spaced title  ").heading, 'Delete "Spaced title"?');
});

test("deleteCardPrompt falls back to this card for an empty title", () => {
  assert.equal(deleteCardPrompt("").heading, 'Delete "this card"?');
  assert.equal(deleteCardPrompt("   \n\t ").heading, 'Delete "this card"?');
});

test("deleteCardPrompt keeps the title as plain text (rendering escapes it)", () => {
  // The dialog renders `heading` as a React text node, so markup and quotes are
  // passed through untouched and escaped by React at render time.
  assert.equal(
    deleteCardPrompt('<b>"unsafe" & co</b>').heading,
    'Delete "<b>"unsafe" & co</b>"?',
  );
});
