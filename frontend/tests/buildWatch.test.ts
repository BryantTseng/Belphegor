import test from "node:test";
import assert from "node:assert/strict";

import { nextBuildState } from "../src/buildWatch.ts";

test("the first non-empty build id is adopted and never stale", () => {
  assert.deepEqual(nextBuildState(null, "abc123"), { seen: "abc123", stale: false });
  assert.deepEqual(nextBuildState("", "abc123"), { seen: "abc123", stale: false });
});

test("the same build id stays current", () => {
  assert.deepEqual(nextBuildState("abc123", "abc123"), { seen: "abc123", stale: false });
});

test("a different non-empty id flags stale and keeps the original", () => {
  assert.deepEqual(nextBuildState("abc123", "def456"), { seen: "abc123", stale: true });
  // The original id survives further polls, so the banner cannot be re-adopted.
  assert.deepEqual(nextBuildState("abc123", "def456"), { seen: "abc123", stale: true });
});

test("missing or empty incoming ids never flag stale", () => {
  for (const incoming of [null, undefined, ""]) {
    assert.deepEqual(
      nextBuildState("abc123", incoming),
      { seen: "abc123", stale: false },
      `incoming ${String(incoming)} must be ignored`,
    );
  }
});

test("no id at all leaves the seen value empty", () => {
  assert.deepEqual(nextBuildState(null, null), { seen: "", stale: false });
  assert.deepEqual(nextBuildState(null, undefined), { seen: "", stale: false });
  assert.deepEqual(nextBuildState(null, ""), { seen: "", stale: false });
});

test("whitespace-only ids are treated as missing", () => {
  assert.deepEqual(nextBuildState(null, "   "), { seen: "", stale: false });
  assert.deepEqual(nextBuildState("abc123", "   "), { seen: "abc123", stale: false });
});
