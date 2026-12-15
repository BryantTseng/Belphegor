import test from "node:test";
import assert from "node:assert/strict";

import {
  MAX_OPTION_LENGTH,
  RUN_BADGE_COLORS,
  buildRunBadges,
  formatClock,
  formatDuration,
  formatLiveDuration,
  kindLabel,
  nodeRoleLabel,
  runBadgeColor,
  runBadgeAria,
  runBadgeForNode,
  runBadgeShort,
  runHeadline,
  runIndexLabel,
  runIntent,
  runMetaLabel,
  runOptionLabel,
  runStatusLabel,
  runTitle,
  shortCommit,
  subagentCountLabel,
} from "../src/runLabel.ts";
import type { ActivityNode, Run } from "../src/types.ts";

/** ISO instant whose local wall clock is exactly hh:mm on 2026-01-02. */
function localIso(hours: number, minutes: number): string {
  return new Date(2026, 0, 2, hours, minutes, 0, 0).toISOString();
}

function makeRun(overrides: Partial<Run> = {}): Run {
  return {
    run_id: "run-1",
    status: "completed",
    started_at: localIso(9, 5),
    ...overrides,
  };
}

function makeNode(overrides: Partial<ActivityNode> = {}): ActivityNode {
  return {
    id: "node-1",
    parent_id: "root",
    name: "child",
    kind: "subagent",
    ...overrides,
  };
}

test("runOptionLabel renders index, local time, status, and label", () => {
  const run = makeRun({
    index: 4,
    total: 7,
    status: "DONE",
    label: "Fix comment author alignment",
    started_at: localIso(10, 11),
  });
  assert.equal(runOptionLabel(run), "#4/7 · 10:11 · Done — Fix comment author alignment");
});

test("runOptionLabel falls back sanely for legacy runs without index or label", () => {
  assert.equal(runOptionLabel(makeRun()), "09:05 · Done — Run");
  assert.equal(runOptionLabel(makeRun({ index: 3, total: null })), "#3 · 09:05 · Done — Run");
});

test("runOptionLabel clips only the intent and keeps the prefix readable", () => {
  const intent = "T".repeat(80);
  const label = runOptionLabel(
    makeRun({ index: 1, total: 2, status: "done", started_at: localIso(10, 11), label: intent }),
  );
  const prefix = "#1/2 · 10:11 · Done";
  assert.equal(label.length, MAX_OPTION_LENGTH);
  assert.equal(label.startsWith(`${prefix} — `), true);
  assert.equal(label.endsWith("T…"), true);
});

test("runOptionLabel handles missing and invalid timestamps", () => {
  assert.equal(runOptionLabel(makeRun({ started_at: null })), "— · Done — Run");
  assert.equal(
    runOptionLabel(makeRun({ started_at: "not-a-date", status: null })),
    "— · Unknown — Run",
  );
});

test("runHeadline prefers label, then trigger, then kind without a marker", () => {
  assert.equal(runHeadline(makeRun({ label: "Fix alignment", kind: "plan" })), "Fix alignment");
  assert.equal(runHeadline(makeRun({ trigger: "comment 42" })), "comment 42");
  assert.equal(runHeadline(makeRun({ kind: "follow-up" })), "Follow-up");
});

test("runIntent prefers label, then trigger, then kind, without duplicating the kind", () => {
  assert.equal(runIntent(makeRun({ label: "Fix alignment", kind: "plan" })), "Plan — Fix alignment");
  assert.equal(runIntent(makeRun({ label: "Plan: fix alignment", kind: "plan" })), "Plan: fix alignment");
  assert.equal(runIntent(makeRun({ label: "Plan — fix alignment", kind: "plan" })), "Plan — fix alignment");
  assert.equal(runIntent(makeRun({ trigger: "comment 42", kind: "implement" })), "Implement — comment 42");
  assert.equal(runIntent(makeRun({ kind: "follow-up" })), "Follow-up");
  assert.equal(runIntent(makeRun({ kind: "new" })), "New session");
});

test("runOptionLabel includes a compact kind marker when it adds information", () => {
  const run = makeRun({
    index: 4,
    total: 7,
    status: "DONE",
    label: "Fix alignment",
    kind: "plan",
    started_at: localIso(10, 11),
  });
  assert.equal(runOptionLabel(run), "#4/7 · 10:11 · Done — Plan — Fix alignment");
});

test("kindLabel normalizes known kinds and falls back to Run", () => {
  assert.equal(kindLabel("plan"), "Plan");
  assert.equal(kindLabel("implement"), "Implement");
  assert.equal(kindLabel("follow-up"), "Follow-up");
  assert.equal(kindLabel("resume"), "Resume");
  assert.equal(kindLabel("new"), "New session");
  assert.equal(kindLabel("new_session"), "New session");
  assert.equal(kindLabel(undefined), "Run");
  assert.equal(kindLabel("anything-else"), "Run");
});

test("nodeRoleLabel prefers role, falls back to kind, then agent", () => {
  assert.equal(nodeRoleLabel({ kind: "subagent", role: " explore " }), "explore");
  assert.equal(nodeRoleLabel({ kind: "subagent", role: "  " }), "subagent");
  assert.equal(nodeRoleLabel({ kind: "main", role: null }), "main");
  assert.equal(nodeRoleLabel({ kind: "", role: null }), "agent");
  assert.equal(nodeRoleLabel({ kind: null, role: null }), "agent");
});

test("runIndexLabel formats index/total combinations", () => {
  assert.equal(runIndexLabel(makeRun({ index: 4, total: 7 })), "#4/7");
  assert.equal(runIndexLabel(makeRun({ index: 4 })), "#4");
  assert.equal(runIndexLabel(makeRun({ index: 9, total: 4 })), "#9");
  assert.equal(runIndexLabel(makeRun({ total: 7 })), "");
});

test("runMetaLabel renders range, duration, model, count, and HEAD", () => {
  const run = makeRun({
    started_at: localIso(10, 11),
    ended_at: localIso(10, 23),
    model: "gpt-x",
    git_footer: "workdir `kb-agent` · commit `abcdef1234567`",
  });
  assert.equal(
    runMetaLabel(run, 3),
    "10:11–10:23 (12m) · gpt-x · 3 subagents · HEAD abcdef1",
  );
});

test("runMetaLabel omits missing parts and pluralizes subagents", () => {
  assert.equal(runMetaLabel(makeRun({ started_at: null }), 1), "1 subagent");
  assert.equal(runMetaLabel(makeRun({ started_at: null }), 0), "0 subagents");
  assert.equal(runMetaLabel(makeRun({ ended_at: null }), 2), "09:05 · 2 subagents");
  assert.equal(
    runMetaLabel(makeRun({ started_at: null, git_footer: "branch `feature/x`" }), 4),
    "4 subagents",
  );
});

test("formatLiveDuration renders seconds, minutes, and hours compactly", () => {
  assert.equal(formatLiveDuration(45_000), "45s");
  assert.equal(formatLiveDuration(4 * 60_000 + 32_000), "4m 32s");
  assert.equal(formatLiveDuration(65 * 60_000), "1h 5m");
  assert.equal(formatLiveDuration(60 * 60_000), "1h");
  assert.equal(formatLiveDuration(-5_000), "0s");
  assert.equal(formatLiveDuration(null), "");
});

test("runMetaLabel ticks a live run against the supplied clock", () => {
  const run = makeRun({ status: "running", started_at: localIso(10, 11), ended_at: null });
  const now = Date.parse(localIso(10, 23)) + 32_000;
  assert.equal(runMetaLabel(run, 0, now), "10:11–now (12m 32s) · 0 subagents");
});

test("runMetaLabel clamps a clock before the start to 0s", () => {
  const run = makeRun({ status: "running", started_at: localIso(10, 11), ended_at: null });
  const now = Date.parse(localIso(10, 5));
  assert.equal(runMetaLabel(run, 2, now), "10:11–now (0s) · 2 subagents");
});

test("runMetaLabel keeps the fixed range for an ended run even with a clock", () => {
  const run = makeRun({ started_at: localIso(10, 11), ended_at: localIso(10, 23) });
  const now = Date.parse(localIso(11, 0));
  assert.equal(runMetaLabel(run, 3, now), "10:11–10:23 (12m) · 3 subagents");
});

test("runTitle includes the live range and duration", () => {
  const run = makeRun({ status: "running", started_at: localIso(10, 11), ended_at: null });
  const now = Date.parse(localIso(10, 23)) + 32_000;
  const title = runTitle(run, 0, now);
  assert.equal(title.includes("10:11–now"), true, title);
  assert.equal(title.includes("(12m 32s)"), true, title);
});

test("clock, duration, commit, and plural helpers stay compact", () => {
  assert.equal(formatClock(localIso(7, 5)), "07:05");
  assert.equal(formatClock(null), "—");
  assert.equal(formatDuration(12 * 60_000), "12m");
  assert.equal(formatDuration(61 * 60_000), "1h 1m");
  assert.equal(formatDuration(2 * 60 * 60_000), "2h");
  assert.equal(formatDuration(null), "");
  assert.equal(shortCommit("commit `abcdef1234567`"), "abcdef1");
  assert.equal(shortCommit("HEAD abcdef1234567"), "abcdef1");
  assert.equal(shortCommit("branch `feature/x`"), "");
  assert.equal(shortCommit(null), "");
  assert.equal(subagentCountLabel(1), "1 subagent");
  assert.equal(subagentCountLabel(3), "3 subagents");
});

test("runTitle includes the full run details and opaque session id", () => {
  const run = makeRun({
    index: 4,
    total: 7,
    status: "DONE",
    kind: "plan",
    label: "Fix alignment",
    started_at: localIso(10, 11),
    ended_at: localIso(10, 23),
    model: "gpt-x",
    session_id: "sess-123",
    git_footer: "commit `abcdef1234567`",
  });
  const title = runTitle(run, 2);
  for (const part of [
    "#4/7",
    "Done",
    "Plan",
    "Fix alignment",
    "10:11–10:23",
    "(12m)",
    "gpt-x",
    "2 subagents",
    "HEAD abcdef1",
    "sess-123",
  ]) {
    assert.equal(title.includes(part), true, `expected ${JSON.stringify(title)} to include ${part}`);
  }
});

test("runTitle keeps a separate trigger when the label differs", () => {
  const title = runTitle(makeRun({ label: "Fix", trigger: "comment 42" }), 0);
  assert.equal(title.includes("Fix"), true);
  assert.equal(title.includes("trigger: comment 42"), true);
});

test("runStatusLabel humanizes every status and never echoes a raw enum", () => {
  assert.equal(runStatusLabel(makeRun({ status: "DONE" })), "Done");
  assert.equal(runStatusLabel(makeRun({ status: "completed" })), "Done");
  assert.equal(runStatusLabel(makeRun({ status: "NEEDS_INPUT" })), "Needs input");
  assert.equal(runStatusLabel(makeRun({ status: "running" })), "Running");
  assert.equal(runStatusLabel(makeRun({ status: "in_progress" })), "Running");
  assert.equal(runStatusLabel(makeRun({ status: "cancelled" })), "⏹ Interrupted");
  assert.equal(runStatusLabel(makeRun({ status: "stopped" })), "⏹ Interrupted");
  assert.equal(runStatusLabel(makeRun({ status: "failed" })), "Failed");
  assert.equal(runStatusLabel(makeRun({ status: "WEIRD_STATE" })), "Weird state");
  assert.equal(runStatusLabel(makeRun({ status: null })), "Unknown");
});

test("runStatusLabel prefers the explicit interrupted/stalled flags over status", () => {
  assert.equal(runStatusLabel(makeRun({ status: "running", interrupted: true })), "⏹ Interrupted");
  assert.equal(
    runStatusLabel(makeRun({ status: "running", interrupt_reason: "steer" })),
    "⏹ Interrupted",
  );
  assert.equal(runStatusLabel(makeRun({ status: "running", stalled: true })), "Stalled");
});

test("runOptionLabel shows the humanized status for a needs-input run", () => {
  assert.equal(
    runOptionLabel(makeRun({ status: "NEEDS_INPUT", ended_at: null, started_at: null })),
    "— · Needs input — Run",
  );
});

test("runBadgeShort prefers the run index and falls back to run", () => {
  assert.equal(runBadgeShort(makeRun({ index: 4 })), "#4");
  assert.equal(runBadgeShort(makeRun({ index: 12 })), "#12");
  assert.equal(runBadgeShort(makeRun({ index: null })), "run");
  assert.equal(runBadgeShort(makeRun()), "run");
});

test("runBadgeColor is deterministic, palette-bound, and distinct for indices 1..8", () => {
  assert.equal(runBadgeColor(makeRun({ index: 1 })), runBadgeColor(makeRun({ index: 1 })));
  assert.equal(
    runBadgeColor(makeRun({ run_id: "run-a" })),
    runBadgeColor(makeRun({ run_id: "run-a", label: "different label" })),
  );

  const indexed = Array.from({ length: 8 }, (_, i) =>
    runBadgeColor(makeRun({ run_id: `run-${i + 1}`, index: i + 1 })),
  );
  assert.equal(new Set(indexed).size, 8);
  for (const color of indexed) {
    assert.equal(RUN_BADGE_COLORS.includes(color), true, `unexpected color ${color}`);
  }

  const fallback = runBadgeColor(makeRun({ run_id: "no-index-run" }));
  assert.equal(fallback, runBadgeColor(makeRun({ run_id: "no-index-run" })));
  assert.equal(RUN_BADGE_COLORS.includes(fallback), true);
});

test("buildRunBadges counts attributed non-root nodes and skips roots", () => {
  const runs = [
    makeRun({ run_id: "run-1", index: 1, total: 3 }),
    makeRun({ run_id: "run-2", index: 2, total: 3 }),
    makeRun({ run_id: "run-3", index: 3, total: 3 }),
  ];
  const nodes: ActivityNode[] = [
    // Root/main nodes never count, even when they carry a run id.
    makeNode({ id: "main", parent_id: null, kind: "main", run_id: "run-1" }),
    // `parent_id == null` is a root even without kind "main".
    makeNode({ id: "orphan", parent_id: null, run_id: "run-1" }),
    makeNode({ id: "c1", run_id: "run-1" }),
    makeNode({ id: "c2", run_id: "run-1" }),
    makeNode({ id: "c3", run_id: "run-2" }),
    // Empty/whitespace run ids join the unattributed bucket.
    makeNode({ id: "u1", run_id: null }),
    makeNode({ id: "u2", run_id: "  " }),
  ];

  const index = buildRunBadges(runs, nodes);

  assert.equal(index.byRun["run-1"].count, 2);
  assert.equal(index.byRun["run-2"].count, 1);
  assert.equal(index.byRun["run-3"].count, 0);

  // Legend only lists runs with members and preserves the runs[] order.
  assert.deepEqual(
    index.legend.map((badge) => badge.runId),
    ["run-1", "run-2"],
  );

  assert.notEqual(index.unattributed, null);
  assert.equal(index.unattributed?.runId, "");
  assert.equal(index.unattributed?.short, "—");
  assert.equal(index.unattributed?.intent, "Unattributed");
  assert.equal(index.unattributed?.count, 2);
  assert.equal(index.unattributed?.title, "Unattributed · 2 subagents");
});

test("buildRunBadges omits the unattributed bucket when everything is attributed", () => {
  const index = buildRunBadges(
    [makeRun({ run_id: "run-1", index: 1 })],
    [makeNode({ run_id: "run-1" })],
  );
  assert.equal(index.unattributed, null);
  assert.equal(index.legend.length, 1);
});

test("runBadgeForNode returns badges for children and null for roots/unknown runs", () => {
  const runs = [makeRun({ run_id: "run-1", index: 1, label: "Fix alignment" })];
  const child = makeNode({ id: "c1", run_id: "run-1" });
  const index = buildRunBadges(runs, [child, makeNode({ id: "u1", run_id: null })]);

  assert.equal(runBadgeForNode(index, child), index.byRun["run-1"]);
  assert.equal(runBadgeForNode(index, makeNode({ id: "main", parent_id: null, kind: "main", run_id: "run-1" })), null);
  assert.equal(runBadgeForNode(index, makeNode({ id: "x", run_id: "run-unknown" })), null);
  assert.equal(runBadgeForNode(index, makeNode({ id: "u1", run_id: null })), index.unattributed);
});

test("run badges expose index, label, color, and tooltip detail", () => {
  const run = makeRun({
    run_id: "run-4",
    index: 4,
    total: 7,
    status: "DONE",
    kind: "plan",
    label: "Fix alignment",
    started_at: localIso(10, 11),
  });
  const index = buildRunBadges([run], [makeNode({ run_id: "run-4" })]);
  const badge = index.byRun["run-4"];

  assert.equal(badge.short, "#4");
  assert.equal(badge.indexLabel, "#4/7");
  assert.equal(badge.intent.includes("Fix alignment"), true, badge.intent);
  assert.equal(badge.title.includes("#4/7"), true, badge.title);
  assert.equal(badge.title.includes("Fix alignment"), true, badge.title);
  assert.equal(badge.title.includes("1 subagent"), true, badge.title);
  assert.equal(RUN_BADGE_COLORS.includes(badge.color), true);
});

test("runBadgeAria never says run run and labels the unattributed bucket", () => {
  const indexed = buildRunBadges(
    [makeRun({ run_id: "run-4", index: 4, total: 7, label: "Fix alignment" })],
    [makeNode({ run_id: "run-4" })],
  ).byRun["run-4"];
  assert.equal(runBadgeAria(indexed).startsWith("run #4/7 ("), true);
  assert.equal(runBadgeAria(indexed).includes("Fix alignment"), true);

  const legacy = buildRunBadges(
    [makeRun({ run_id: "run-legacy", index: null, label: "Old run" })],
    [makeNode({ run_id: "run-legacy" })],
  ).byRun["run-legacy"];
  assert.equal(runBadgeAria(legacy).startsWith("run ("), true);
  assert.equal(runBadgeAria(legacy).includes("run run"), false);

  const bucket = buildRunBadges([], [makeNode({ run_id: null })]).unattributed;
  assert.equal(bucket != null, true);
  assert.equal(runBadgeAria(bucket!), "unattributed agent");
});
