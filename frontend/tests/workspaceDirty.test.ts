import test from "node:test";
import assert from "node:assert/strict";

import { dirtyHiddenCount, dirtyLabel, dirtySummaryText, dirtyTooltip } from "../src/workspace.ts";

test("unknown git state reads as an em dash", () => {
  assert.equal(dirtyLabel(null), "—");
  assert.equal(dirtyLabel(undefined), "—");
  assert.equal(dirtyLabel({}), "—");
  assert.equal(dirtyLabel({ dirty: null, dirty_count: 3 }), "—");
});

test("a clean worktree reads as no", () => {
  assert.equal(dirtyLabel({ dirty: false }), "no");
  assert.equal(dirtyLabel({ dirty: false, dirty_count: 0 }), "no");
});

test("a single changed file is singular", () => {
  assert.equal(dirtyLabel({ dirty: true, dirty_count: 1 }), "1 file");
  assert.equal(dirtyLabel({ dirty: true }), "1 file");
  assert.equal(dirtyLabel({ dirty: true, dirty_count: 0 }), "1 file");
});

test("several changed files are plural", () => {
  assert.equal(dirtyLabel({ dirty: true, dirty_count: 3 }), "3 files");
  assert.equal(dirtyLabel({ dirty: true, dirty_count: 12 }), "12 files");
});

test("tooltip lists sampled paths one per line and explains clean/unknown", () => {
  assert.equal(dirtyTooltip(null), undefined);
  assert.equal(dirtyTooltip({ dirty: null }), undefined);
  assert.equal(dirtyTooltip({ dirty: false }), "No uncommitted changes");
  assert.equal(
    dirtyTooltip({ dirty: true, dirty_files: ["src/a.ts", "README.md"] }),
    "src/a.ts\nREADME.md",
  );
  assert.equal(dirtyTooltip({ dirty: true, dirty_files: [] }), "Uncommitted changes");
});

test("hidden count reports paths beyond the sample", () => {
  assert.equal(dirtyHiddenCount(null), 0);
  assert.equal(
    dirtyHiddenCount({ dirty_count: 3, dirty_files: ["a", "b", "c"] }),
    0,
  );
  assert.equal(dirtyHiddenCount({ dirty_count: 9, dirty_files: ["a", "b"] }), 7);
  assert.equal(dirtyHiddenCount({ dirty_count: 0, dirty_files: ["a"] }), 0);
});

test("summary line omits zero counts and orders by status", () => {
  assert.equal(dirtySummaryText(null), "");
  assert.equal(dirtySummaryText({}), "");
  assert.equal(dirtySummaryText({ dirty_summary: {} }), "");
  assert.equal(
    dirtySummaryText({
      dirty_summary: { modified: 3, added: 0, deleted: 1, untracked: 2 },
    }),
    "3 modified · 1 deleted · 2 untracked",
  );
});
