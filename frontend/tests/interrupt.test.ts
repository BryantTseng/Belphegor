import test from "node:test";
import assert from "node:assert/strict";

import { canInterrupt, interruptToast } from "../src/utils.ts";

test("canInterrupt is true only for a live run or plan turn", () => {
  assert.equal(canInterrupt({ tone: "live", kind: "run" }), true);
  assert.equal(canInterrupt({ tone: "live", kind: "plan" }), true);
  assert.equal(canInterrupt({ tone: "queued", kind: "queued" }), false);
  assert.equal(canInterrupt({ tone: "ok", kind: null }), false);
  assert.equal(canInterrupt({ tone: "idle", kind: null }), false);
});

test("canInterrupt never offers to interrupt an audit", () => {
  assert.equal(canInterrupt({ tone: "live", kind: "audit" }), false);
});

test("canInterrupt tolerates a card without a resolved status", () => {
  assert.equal(canInterrupt(null), false);
  assert.equal(canInterrupt(undefined), false);
});

test("an interrupted delivery explains that the message now drives the turn", () => {
  assert.equal(
    interruptToast("interrupted"),
    "Interrupted — your message is now driving the turn",
  );
});

test("a queued delivery explains that it starts once the card is free", () => {
  assert.equal(interruptToast("queued"), "Queued — it will start as soon as the card is free");
});

test("a stopped delivery points at the Need Action column", () => {
  assert.equal(interruptToast("stopped"), "Stopped — card moved to Need Action");
});

test("interruptToast never returns an empty or placeholder message", () => {
  for (const delivery of ["interrupted", "queued", "stopped"] as const) {
    const text = interruptToast(delivery);
    assert.equal(typeof text, "string");
    assert.ok(text.trim().length > 0);
    assert.equal(text, text.trim());
  }
});
