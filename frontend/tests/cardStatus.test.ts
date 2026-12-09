import test from "node:test";
import assert from "node:assert/strict";

import { activeFlagLabel, resolveCardStatus, statusActivityInput } from "../src/utils.ts";
import type { ActivityNode, Card, Run } from "../src/types.ts";

function makeCard(overrides: Partial<Card> = {}): Card {
  return {
    id: "card-1",
    title: "Why would status be idle",
    list_id: "list-todo",
    list_name: "To-Do",
    ...overrides,
  };
}

function makeRun(runId: string, overrides: Partial<Run> = {}): Run {
  return {
    run_id: runId,
    status: "running",
    started_at: "2026-01-02T09:05:00Z",
    ...overrides,
  };
}

function makeNode(overrides: Partial<ActivityNode> & Pick<ActivityNode, "id">): ActivityNode {
  return {
    name: overrides.id,
    kind: "subagent",
    state: "running",
    ...overrides,
  };
}

test("a live plan run wins when the card flag is still null", () => {
  assert.deepEqual(
    resolveCardStatus({
      card: makeCard({ active: null }),
      runs: [makeRun("run-1", { kind: "plan", status: "running" })],
    }),
    { kind: "plan", title: "Planning", tone: "live" },
  );
});

test("the fresh board flag is used when the card query has no flag", () => {
  assert.deepEqual(
    resolveCardStatus({ card: makeCard({ active: null }), boardActive: "plan" }),
    { kind: "plan", title: "Planning", tone: "live" },
  );
  assert.deepEqual(
    resolveCardStatus({ card: makeCard({ active: null }), boardActive: "audit" }),
    { kind: "audit", title: "Auditing", tone: "live" },
  );
});

test("a queued run reports Queued instead of Running or Idle", () => {
  assert.deepEqual(
    resolveCardStatus({
      card: makeCard({ active: null }),
      runs: [makeRun("run-1", { kind: "queued", status: "queued" })],
    }),
    { kind: "queued", title: "Queued", tone: "queued" },
  );
  // The status alone is enough: the backend may omit the kind.
  assert.deepEqual(
    resolveCardStatus({ card: makeCard(), runs: [makeRun("run-1", { status: "queued" })] }),
    { kind: "queued", title: "Queued", tone: "queued" },
  );
});

test("a queued card or board flag resolves to Queued with the queued tone", () => {
  assert.deepEqual(
    resolveCardStatus({ card: makeCard({ active: "queued" }) }),
    { kind: "queued", title: "Queued", tone: "queued" },
  );
  assert.deepEqual(
    resolveCardStatus({ card: makeCard({ active: null }), boardActive: "queued" }),
    { kind: "queued", title: "Queued", tone: "queued" },
  );
  // A live flag still outranks queued, and Done still settles a queued card.
  assert.deepEqual(
    resolveCardStatus({
      card: makeCard({ active: "plan" }),
      boardActive: "queued",
      runs: [makeRun("run-queued", { status: "queued" })],
    }),
    { kind: "plan", title: "Planning", tone: "live" },
  );
  assert.deepEqual(
    resolveCardStatus({ card: makeCard({ done: true, active: "queued" }) }),
    { kind: null, title: "Done", tone: "ok" },
  );
});

test("a queued run beats a stale live node, but a live run still wins", () => {
  const queued = makeRun("run-queued", { status: "queued" });
  const staleNode = makeNode({ id: "agent-stale", state: "running" });
  assert.deepEqual(
    resolveCardStatus({ card: makeCard({ active: null }), runs: [queued], nodes: [staleNode] }),
    { kind: "queued", title: "Queued", tone: "queued" },
  );
  assert.deepEqual(
    resolveCardStatus({
      card: makeCard({ active: null }),
      runs: [queued, makeRun("run-live", { kind: "plan", status: "running" })],
      nodes: [staleNode],
    }),
    { kind: "plan", title: "Planning", tone: "live" },
  );
});

test("cached activity only counts while the Agents tab is open", () => {
  const runs = [makeRun("run-1", { kind: "plan", status: "running" })];
  const nodes = [makeNode({ id: "agent-1", state: "running" })];

  // The activity query is disabled outside Agents but its cache survives; a
  // reopened drawer must not resurrect a live badge from it.
  assert.deepEqual(statusActivityInput("details", runs, nodes), { runs: [], nodes: [] });
  assert.deepEqual(
    resolveCardStatus({
      card: makeCard({ active: null }),
      ...statusActivityInput("comments", runs, nodes),
    }),
    { kind: null, title: "Idle", tone: "idle" },
  );
});

test("the Agents tab passes activity through for the status", () => {
  const runs = [makeRun("run-1", { kind: "plan", status: "running" })];
  const nodes = [makeNode({ id: "agent-1", state: "running" })];

  assert.deepEqual(statusActivityInput("agents", runs, nodes), { runs, nodes });
  assert.deepEqual(statusActivityInput("agents", undefined, undefined), { runs: [], nodes: [] });
  assert.deepEqual(
    resolveCardStatus({
      card: makeCard({ active: null }),
      ...statusActivityInput("agents", runs, nodes),
    }),
    { kind: "plan", title: "Planning", tone: "live" },
  );
});

test("a done card beats stale live board, run and node data", () => {
  assert.deepEqual(
    resolveCardStatus({
      card: makeCard({ done: true, active: null }),
      boardActive: "run",
      runs: [makeRun("run-1", { status: "running" })],
      nodes: [makeNode({ id: "agent-1", state: "running" })],
    }),
    { kind: null, title: "Done", tone: "ok" },
  );
});

test("the card's own audit flag maps to Auditing", () => {
  assert.deepEqual(resolveCardStatus({ card: makeCard({ active: "audit" }) }), {
    kind: "audit",
    title: "Auditing",
    tone: "live",
  });
  // An activity run kind audit is treated the same way.
  assert.deepEqual(
    resolveCardStatus({
      card: makeCard({ active: null }),
      runs: [makeRun("run-1", { kind: "audit", status: "in_progress" })],
    }),
    { kind: "audit", title: "Auditing", tone: "live" },
  );
});

test("a live node without a run still reports Running", () => {
  assert.deepEqual(
    resolveCardStatus({
      card: makeCard({ active: null }),
      nodes: [makeNode({ id: "agent-1", state: "running" })],
    }),
    { kind: "run", title: "Running", tone: "live" },
  );
});

test("everything settled reports Idle, never Running", () => {
  const status = resolveCardStatus({
    card: makeCard({ active: null }),
    runs: [
      makeRun("run-1", { status: "completed", ended_at: "2026-01-02T09:10:00Z" }),
      makeRun("run-2", { status: "failed", ended_at: "2026-01-02T09:20:00Z" }),
    ],
    nodes: [makeNode({ id: "agent-1", state: "done", ended_at: "2026-01-02T09:10:00Z" })],
  });
  assert.deepEqual(status, { kind: null, title: "Idle", tone: "idle" });
});

test("a newest run that ended NEEDS_INPUT reports Needs input instead of Idle", () => {
  assert.deepEqual(
    resolveCardStatus({
      card: makeCard({ active: null }),
      lastRunStatus: "NEEDS_INPUT",
      runs: [makeRun("run-1", { status: "needs_input", ended_at: "2026-01-02T09:10:00Z" })],
      nodes: [makeNode({ id: "agent-1", state: "done", ended_at: "2026-01-02T09:10:00Z" })],
    }),
    { kind: null, title: "Needs input", tone: "needs" },
  );
});

test("a live run still wins over a NEEDS_INPUT last run status", () => {
  assert.deepEqual(
    resolveCardStatus({
      card: makeCard({ active: null }),
      lastRunStatus: "NEEDS_INPUT",
      runs: [makeRun("run-live", { kind: "plan", status: "running" })],
    }),
    { kind: "plan", title: "Planning", tone: "live" },
  );
  // The card's own live flag outranks it too.
  assert.deepEqual(
    resolveCardStatus({
      card: makeCard({ active: "run" }),
      lastRunStatus: "NEEDS_INPUT",
    }),
    { kind: "run", title: "Running", tone: "live" },
  );
});

test("a queued card still wins over a NEEDS_INPUT last run status", () => {
  assert.deepEqual(
    resolveCardStatus({
      card: makeCard({ active: "queued" }),
      lastRunStatus: "NEEDS_INPUT",
    }),
    { kind: "queued", title: "Queued", tone: "queued" },
  );
});

test("a done card stays Done even when the last run ended NEEDS_INPUT", () => {
  assert.deepEqual(
    resolveCardStatus({
      card: makeCard({ done: true, active: null }),
      lastRunStatus: "NEEDS_INPUT",
    }),
    { kind: null, title: "Done", tone: "ok" },
  );
});

test("a DONE last run status still resolves to Idle", () => {
  assert.deepEqual(
    resolveCardStatus({
      card: makeCard({ active: null }),
      lastRunStatus: "DONE",
    }),
    { kind: null, title: "Idle", tone: "idle" },
  );
});

test("non-needs last run statuses settle on Idle", () => {
  for (const lastRunStatus of ["failed", "cancelled", "", null]) {
    assert.deepEqual(
      resolveCardStatus({ card: makeCard({ active: null }), lastRunStatus }),
      { kind: null, title: "Idle", tone: "idle" },
      `lastRunStatus ${JSON.stringify(lastRunStatus)} must read Idle`,
    );
  }
});

test("activeFlagLabel(null) returns Running, so the resolver must not call it with null", () => {
  // Documenting the trap: a naive `activeFlagLabel(card.active)` renders
  // "Running" for an idle card.
  assert.equal(activeFlagLabel(null).title, "Running");
  const idle = resolveCardStatus({ card: makeCard({ active: null }) });
  assert.equal(idle.title, "Idle");
  assert.notEqual(idle.title, activeFlagLabel(null).title);
});
