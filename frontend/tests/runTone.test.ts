import test from "node:test";
import assert from "node:assert/strict";

import { isRunLive, runTone } from "../src/utils.ts";
import type { Run } from "../src/types.ts";

function makeRun(overrides: Partial<Run> = {}): Run {
  return {
    run_id: "run-1",
    status: "running",
    started_at: "2026-01-02T09:05:00Z",
    ...overrides,
  };
}

const ENDED = "2026-01-02T09:20:00Z";

test("an executing run is live", () => {
  assert.equal(runTone(makeRun({ status: "running", ended_at: null })), "live");
  assert.equal(runTone(makeRun({ status: "in_progress", ended_at: null })), "live");
  assert.equal(isRunLive(makeRun({ status: "in_progress", ended_at: null })), true);
});

test("an ended DONE run is ok, never live", () => {
  const run = makeRun({ status: "DONE", ended_at: ENDED });
  assert.equal(runTone(run), "ok");
  assert.equal(isRunLive(run), false);
});

test("an ended NEEDS_INPUT run is needs, never live", () => {
  const run = makeRun({ status: "NEEDS_INPUT", ended_at: ENDED });
  assert.equal(runTone(run), "needs");
  assert.equal(isRunLive(run), false);
});

test("an interrupted run is cancelled even when its status looks active", () => {
  for (const run of [
    makeRun({ status: "running", ended_at: null, interrupted: true }),
    makeRun({ status: "running", ended_at: null, interrupt_reason: "steer" }),
    makeRun({ status: "running", ended_at: null, interrupt_reason: "stop" }),
    makeRun({ status: "cancelled", ended_at: ENDED }),
    makeRun({ status: "stopped", ended_at: ENDED }),
  ]) {
    assert.equal(runTone(run), "cancelled", `${run.status} should read cancelled`);
    assert.equal(isRunLive(run), false);
  }
});

test("a stalled run never looks live", () => {
  const run = makeRun({ status: "running", ended_at: null, stalled: true });
  assert.equal(runTone(run), "stalled");
  assert.equal(isRunLive(run), false);
});

test("a failed run is an error, not a finished one", () => {
  assert.equal(runTone(makeRun({ status: "failed", ended_at: ENDED })), "error");
  assert.equal(runTone(makeRun({ status: "ERROR", ended_at: ENDED })), "error");
});

test("an ended run with an unknown status still reads ok", () => {
  const run = makeRun({ status: "something_odd", ended_at: ENDED });
  assert.equal(runTone(run), "ok");
  assert.equal(isRunLive(run), false);
});

test("a run without a status or an end is idle", () => {
  const run = makeRun({ status: null, ended_at: null });
  assert.equal(runTone(run), "idle");
  assert.equal(isRunLive(run), false);
});

test("two runs can never both report live when one has ended", () => {
  // The drawer bug: run #5 (NEEDS_INPUT, ended) sat next to run #6 (running)
  // and both dots were green. Only the actually-running turn may be live.
  const ended = makeRun({ run_id: "run-5", status: "NEEDS_INPUT", ended_at: ENDED });
  const running = makeRun({ run_id: "run-6", status: "running", ended_at: null });
  const tones = [ended, running].map(runTone);
  assert.deepEqual(tones, ["needs", "live"]);
  assert.equal(tones.filter((tone) => tone === "live").length, 1);
  assert.equal([ended, running].filter((run) => isRunLive(run)).length, 1);

  // Even an ended run whose status still says "running" is not live.
  const stale = makeRun({ run_id: "run-7", status: "running", ended_at: ENDED });
  assert.equal(runTone(stale), "ok");
  assert.equal([stale, running].filter((run) => isRunLive(run)).length, 1);
});
