import test from "node:test";
import assert from "node:assert/strict";

import { reportBadgeState } from "../src/reportBadge.ts";

test("a live run shows Working with a LIVE pill regardless of saved status", () => {
  const badge = reportBadgeState(true, "NEEDS_INPUT");
  assert.equal(badge.text, "Working…");
  assert.equal(badge.status, "LIVE");
  assert.match(badge.title, /previous saved report is NEEDS_INPUT/);
});

test("a live run still reports a run in progress with no saved status", () => {
  const badge = reportBadgeState(true, null);
  assert.equal(badge.text, "Working…");
  assert.equal(badge.status, "LIVE");
  assert.match(badge.title, /run is in progress/i);
});

test("a live run mentions the previous saved status when supplied", () => {
  const badge = reportBadgeState(true, "DONE");
  assert.equal(badge.text, "Working…");
  assert.equal(badge.status, "LIVE");
  assert.match(badge.title, /DONE/);
});

test("a saved NEEDS_INPUT report reads Needs input", () => {
  const badge = reportBadgeState(false, "NEEDS_INPUT");
  assert.equal(badge.text, "Needs input");
  assert.equal(badge.status, "NEEDS_INPUT");
});

test("a saved DONE report reads Review with the DONE status", () => {
  const badge = reportBadgeState(false, "DONE");
  assert.equal(badge.text, "Review");
  assert.equal(badge.status, "DONE");
});

test("any other saved status reads Review and preserves the status", () => {
  const badge = reportBadgeState(false, "RUNNING");
  assert.equal(badge.text, "Review");
  assert.equal(badge.status, "RUNNING");
});

test("an empty or missing saved status behaves like NEEDS_INPUT", () => {
  for (const status of ["", null, undefined]) {
    const badge = reportBadgeState(false, status);
    assert.equal(badge.text, "Needs input");
    assert.equal(badge.status, "NEEDS_INPUT");
  }
});
