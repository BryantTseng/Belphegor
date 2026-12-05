import test from "node:test";
import assert from "node:assert/strict";

import {
  ALL_RUNS,
  countByRun,
  defaultRunScope,
  filterNodesForRun,
  isRootNode,
  nodeRunId,
} from "../src/runScope.ts";
import type { ActivityNode, Run } from "../src/types.ts";

function makeNode(overrides: Partial<ActivityNode> & Pick<ActivityNode, "id">): ActivityNode {
  return {
    name: overrides.id,
    kind: "subagent",
    state: "done",
    ...overrides,
  };
}

function makeRun(runId: string, overrides: Partial<Run> = {}): Run {
  return {
    run_id: runId,
    status: "completed",
    started_at: "2026-01-02T09:05:00Z",
    ...overrides,
  };
}

const root = makeNode({ id: "root", parent_id: null, kind: "main" });
const a1 = makeNode({ id: "a1", parent_id: "root", run_id: "run-a" });
const a2 = makeNode({ id: "a2", parent_id: "a1", run_id: "run-a" });
const b1 = makeNode({ id: "b1", parent_id: "root", run_id: "run-b" });
const legacy = makeNode({ id: "legacy", parent_id: "root", run_id: null });
const nodes = [root, a1, a2, b1, legacy];

test("nodeRunId normalizes missing and empty run ids to null", () => {
  assert.equal(nodeRunId(a1), "run-a");
  assert.equal(nodeRunId(legacy), null);
  assert.equal(nodeRunId(makeNode({ id: "unset", parent_id: "root" })), null);
  assert.equal(nodeRunId(makeNode({ id: "empty", run_id: "  " })), null);
});

test("isRootNode pins main and parentless nodes", () => {
  assert.equal(isRootNode(root), true);
  assert.equal(isRootNode(a1), false);
  assert.equal(isRootNode(makeNode({ id: "orphan", parent_id: null, run_id: "run-b" })), true);
});

test("filterNodesForRun keeps the root and only the selected run's children", () => {
  assert.deepEqual(
    filterNodesForRun(nodes, "run-a").map((node) => node.id),
    ["root", "a1", "a2"],
  );
  assert.deepEqual(
    filterNodesForRun(nodes, "run-b").map((node) => node.id),
    ["root", "b1"],
  );
  assert.deepEqual(
    filterNodesForRun(nodes, "run-missing").map((node) => node.id),
    ["root"],
  );
});

test("ALL_RUNS returns every node untouched", () => {
  const filtered = filterNodesForRun(nodes, ALL_RUNS);
  assert.equal(filtered, nodes);
  assert.equal(filtered.length, nodes.length);
});

test("unattributed nodes appear only under ALL_RUNS", () => {
  assert.equal(filterNodesForRun(nodes, ALL_RUNS).some((node) => node.id === "legacy"), true);
  assert.equal(filterNodesForRun(nodes, "run-a").some((node) => node.id === "legacy"), false);
  assert.equal(filterNodesForRun(nodes, "run-b").some((node) => node.id === "legacy"), false);
});

test("a root attributed to another run still survives a scoped filter", () => {
  const attributedRoot = makeNode({ id: "root", parent_id: null, kind: "main", run_id: "run-b" });
  const scoped = [attributedRoot, a1];
  assert.deepEqual(
    filterNodesForRun(scoped, "run-a").map((node) => node.id),
    ["root", "a1"],
  );
});

test("countByRun counts attributed children and excludes roots and unattributed nodes", () => {
  assert.deepEqual(countByRun(nodes), { "run-a": 2, "run-b": 1 });
  assert.deepEqual(countByRun([root, legacy]), {});
  assert.deepEqual(countByRun([]), {});
});

test("defaultRunScope follows the newest run when it has children", () => {
  const runs = [makeRun("run-b"), makeRun("run-a")];
  assert.equal(defaultRunScope(runs, nodes), "run-b");
});

test("defaultRunScope falls back to ALL_RUNS when the newest run has no children", () => {
  const runs = [makeRun("run-c"), makeRun("run-a")];
  assert.equal(defaultRunScope(runs, nodes), ALL_RUNS);
});

test("defaultRunScope falls back to ALL_RUNS without runs", () => {
  assert.equal(defaultRunScope([], nodes), ALL_RUNS);
});
