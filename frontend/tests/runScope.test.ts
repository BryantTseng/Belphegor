import test from "node:test";
import assert from "node:assert/strict";

import {
  ALL_RUNS,
  countByRun,
  defaultRunScope,
  filterNodesForRun,
  isRootNode,
  nodeRunId,
  pickVisibleSelection,
  resolveRunScope,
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

test("a scoped run pins only its own session root", () => {
  const rootA = makeNode({ id: "ses-a", parent_id: null, kind: "main" });
  const rootB = makeNode({ id: "ses-b", parent_id: null, kind: "main" });
  const childB = makeNode({ id: "cb", parent_id: "ses-b", run_id: "run-b" });
  const runs = [
    makeRun("run-b", { session_id: "ses-b" }),
    makeRun("run-a", { session_id: "ses-a" }),
    makeRun("run-legacy", { session_id: "gone" }),
  ];
  const all = [rootB, childB, rootA];
  assert.deepEqual(filterNodesForRun(all, "run-b", runs).map((n) => n.id), ["ses-b", "cb"]);
  assert.deepEqual(filterNodesForRun(all, "run-a", runs).map((n) => n.id), ["ses-a"]);
  // No root for the run's session: fall back to pinning every root.
  assert.deepEqual(
    filterNodesForRun(all, "run-legacy", runs).map((n) => n.id),
    ["ses-b", "ses-a"],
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

test("a nested subagent keeps its earlier-run ancestor in a scoped filter", () => {
  // run-a spawns the parent, run-b spawns the child under it.
  const parent = makeNode({ id: "parent", parent_id: "root", run_id: "run-a" });
  const child = makeNode({ id: "child", parent_id: "parent", run_id: "run-b" });
  const chain = [root, parent, child];
  assert.deepEqual(
    filterNodesForRun(chain, "run-b").map((node) => node.id),
    ["root", "parent", "child"],
  );
  assert.deepEqual(
    filterNodesForRun(chain, "run-a").map((node) => node.id),
    ["root", "parent"],
  );
});

test("resolveRunScope keeps a sticky choice across a new polls array", () => {
  const firstPoll = [makeRun("run-b"), makeRun("run-a")];
  const secondPoll = [makeRun("run-b"), makeRun("run-a")];
  assert.equal(resolveRunScope("run-a", firstPoll, nodes), "run-a");
  assert.equal(resolveRunScope("run-a", secondPoll, nodes), "run-a");
});

test("resolveRunScope falls back to the default for a stale choice", () => {
  const runs = [makeRun("run-b"), makeRun("run-a")];
  assert.equal(resolveRunScope("run-gone", runs, nodes), "run-b");
  assert.equal(resolveRunScope("run-gone", [], nodes), ALL_RUNS);
});

test("resolveRunScope honors an explicit ALL_RUNS choice and no choice", () => {
  const runs = [makeRun("run-b"), makeRun("run-a")];
  assert.equal(resolveRunScope(ALL_RUNS, runs, nodes), ALL_RUNS);
  assert.equal(resolveRunScope(null, runs, nodes), "run-b");
});

test("pickVisibleSelection keeps a visible current node", () => {
  assert.equal(pickVisibleSelection(nodes, "a2"), "a2");
});

test("pickVisibleSelection falls back to the pinned root when hidden", () => {
  const visible = [root, a1, a2];
  assert.equal(pickVisibleSelection(visible, "b1"), "root");
});

test("pickVisibleSelection prefers a live node when nothing is selected", () => {
  const live = makeNode({ id: "live", parent_id: "root", run_id: "run-a", state: "running" });
  assert.equal(pickVisibleSelection([root, live], null), "live");
});

test("pickVisibleSelection never treats a settled or idle node as live", () => {
  // The backend settles children of a closed run to "cancelled" (interrupted
  // run) or "idle". The mirrored isNodeLive must read both as terminal, even
  // when a stale row still looks busy.
  const cancelled = makeNode({
    id: "cancelled",
    parent_id: "root",
    run_id: "run-a",
    state: "cancelled",
    ended_at: "2026-01-02T09:10:00Z",
  });
  const idle = makeNode({ id: "idle", parent_id: "root", run_id: "run-a", state: "idle" });
  assert.equal(pickVisibleSelection([root, cancelled, idle], null), "root");
});

test("pickVisibleSelection returns null for an empty list", () => {
  assert.equal(pickVisibleSelection([], "a1"), null);
  assert.equal(pickVisibleSelection([], null), null);
});
