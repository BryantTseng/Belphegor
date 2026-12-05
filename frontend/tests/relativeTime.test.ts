import test from "node:test";
import assert from "node:assert/strict";

import { fmtRelative } from "../src/utils.ts";

const NOW = Date.parse("2026-06-15T12:00:00Z");

/** ISO timestamp for a comment created `secondsAgo` before the fixed `NOW`. */
function at(secondsAgo: number): string {
  return new Date(NOW - secondsAgo * 1000).toISOString();
}

test("invalid or missing timestamps render an empty string", () => {
  assert.equal(fmtRelative(null, NOW), "");
  assert.equal(fmtRelative(undefined, NOW), "");
  assert.equal(fmtRelative("", NOW), "");
  assert.equal(fmtRelative("not-a-date", NOW), "");
});

test("under a minute reads just now", () => {
  assert.equal(fmtRelative(at(0), NOW), "just now");
  assert.equal(fmtRelative(at(59), NOW), "just now");
});

test("minutes are floored below an hour", () => {
  assert.equal(fmtRelative(at(60), NOW), "1m ago");
  assert.equal(fmtRelative(at(90), NOW), "1m ago");
  assert.equal(fmtRelative(at(59 * 60), NOW), "59m ago");
});

test("hours are floored below a day", () => {
  assert.equal(fmtRelative(at(60 * 60), NOW), "1h ago");
  assert.equal(fmtRelative(at(60 * 60 + 59 * 60), NOW), "1h ago");
  assert.equal(fmtRelative(at(23 * 60 * 60), NOW), "23h ago");
});

test("days are floored up to a week", () => {
  assert.equal(fmtRelative(at(24 * 60 * 60), NOW), "1d ago");
  assert.equal(fmtRelative(at(6 * 24 * 60 * 60), NOW), "6d ago");
});

test("comments a week or older fall back to a locale date", () => {
  const sameYear = fmtRelative(at(7 * 24 * 60 * 60), NOW);
  assert.doesNotMatch(sameYear, /ago/);
  assert.ok(sameYear.length > 0);

  // A different year is included so old comments stay unambiguous.
  assert.match(fmtRelative("2020-06-15T12:00:00Z", NOW), /2020/);
});

test("future timestamps clamp to just now", () => {
  assert.equal(fmtRelative(at(-30), NOW), "just now");
});
