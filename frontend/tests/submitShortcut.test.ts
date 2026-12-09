import test from "node:test";
import assert from "node:assert/strict";

import { isModEnter } from "../src/utils.ts";

test("plain Enter does not submit", () => {
  assert.equal(isModEnter({ key: "Enter", ctrlKey: false, metaKey: false }), false);
});

test("Ctrl+Enter submits", () => {
  assert.equal(isModEnter({ key: "Enter", ctrlKey: true, metaKey: false }), true);
});

test("Cmd+Enter submits", () => {
  assert.equal(isModEnter({ key: "Enter", ctrlKey: false, metaKey: true }), true);
});

test("Shift+Enter does not submit", () => {
  assert.equal(isModEnter({ key: "Enter", ctrlKey: false, metaKey: false }), false);
});

test("Ctrl+Shift+Enter still submits", () => {
  assert.equal(isModEnter({ key: "Enter", ctrlKey: true, metaKey: false }), true);
});

test("a non-Enter key with Ctrl does not submit", () => {
  assert.equal(isModEnter({ key: "k", ctrlKey: true, metaKey: false }), false);
  assert.equal(isModEnter({ key: "a", ctrlKey: false, metaKey: true }), false);
});
