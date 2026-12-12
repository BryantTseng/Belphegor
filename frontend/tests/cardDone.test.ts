import test from "node:test";
import assert from "node:assert/strict";

import { doneDisabledReason, doneTargetFor } from "../src/cardDone.ts";
import type { BoardColumn } from "../src/types.ts";

function column(name: string, type: string | null = "active"): BoardColumn {
  return { id: name.toLowerCase(), name, type };
}

/** Backlog + Doing pair every board has; the Done column varies per test. */
const OPEN_COLUMNS: BoardColumn[] = [column("Backlog", null), column("Doing")];

test("doneTargetFor resolves a closed column even with a custom name", () => {
  const archive = column("Archive", "closed");
  const target = doneTargetFor([...OPEN_COLUMNS, archive], { list_id: "doing" });

  assert.notEqual(target, null);
  assert.deepEqual(target?.column, archive);
  // The custom display name must not matter; the type is what counts.
  assert.equal(target?.column.name, "Archive");
  assert.equal(target?.alreadyDone, false);
});

test("doneTargetFor resolves every Done name alias", () => {
  for (const name of ["Done", "Closed", "Completed", "Complete"]) {
    const done = column(name);
    const target = doneTargetFor([...OPEN_COLUMNS, done], { list_id: "doing" });

    assert.notEqual(target, null, `${name} should resolve to a Done column`);
    assert.deepEqual(target?.column, done, `${name} should be the returned column`);
    assert.equal(target?.alreadyDone, false);
  }
});

test("doneTargetFor returns the Done column, not Backlog or Doing", () => {
  const done = column("Done");
  const target = doneTargetFor([...OPEN_COLUMNS, done], { list_id: "backlog" });

  assert.equal(target?.column.id, done.id);
  assert.notEqual(target?.column.id, "backlog");
  assert.notEqual(target?.column.id, "doing");
});

test("doneTargetFor returns null when the board has no Done column", () => {
  const columns = [column("Backlog", null), column("To-Do"), column("Doing"), column("Need Action")];

  assert.equal(doneTargetFor(columns, { list_id: "doing" }), null);
  // A closed-looking name with a non-closed type is not Done either.
  assert.equal(doneTargetFor([column("Shipped", "active")], { list_id: "shipped" }), null);
});

test("doneTargetFor returns null for an empty board", () => {
  assert.equal(doneTargetFor([], { list_id: "doing" }), null);
  assert.equal(doneTargetFor([], { list_id: "done" }), null);
});

test("alreadyDone is true when the card already sits in the Done column", () => {
  const done = column("Done");
  const target = doneTargetFor([...OPEN_COLUMNS, done], { list_id: done.id });

  assert.equal(target?.alreadyDone, true);
  // The column is still returned so the caller can read the target list id.
  assert.equal(target?.column.id, done.id);
});

test("alreadyDone is true when the card carries done: true from another column", () => {
  const done = column("Done");
  const target = doneTargetFor([...OPEN_COLUMNS, done], { list_id: "doing", done: true });

  assert.equal(target?.alreadyDone, true);
  assert.equal(target?.column.id, done.id);
});

test("alreadyDone is false for an open card", () => {
  const done = column("Done");

  assert.equal(doneTargetFor([...OPEN_COLUMNS, done], { list_id: "doing" })?.alreadyDone, false);
  // done: false is the explicit "not closed" signal.
  assert.equal(
    doneTargetFor([...OPEN_COLUMNS, done], { list_id: "backlog", done: false })?.alreadyDone,
    false,
  );
});

test("doneDisabledReason is null for idle, ok and needs statuses", () => {
  assert.equal(doneDisabledReason({ kind: null, tone: "idle" }), null);
  assert.equal(doneDisabledReason({ kind: null, tone: "ok" }), null);
  assert.equal(doneDisabledReason({ kind: "run", tone: "needs" }), null);
  assert.equal(doneDisabledReason({ kind: "plan", tone: "ok" }), null);
});

test("doneDisabledReason asks the user to wait for a running audit", () => {
  assert.equal(doneDisabledReason({ kind: "audit", tone: "live" }), "Wait for the audit to finish");
  // The kind wins even if the tone is odd: an audit can never be interrupted.
  assert.equal(doneDisabledReason({ kind: "audit", tone: "ok" }), "Wait for the audit to finish");
});

test("doneDisabledReason asks the user to wait for a queued run", () => {
  assert.equal(
    doneDisabledReason({ kind: "queued", tone: "queued" }),
    "Wait for the queued run to start or stop it first",
  );
});

test("doneDisabledReason asks the user to stop the running turn", () => {
  assert.equal(doneDisabledReason({ kind: "run", tone: "live" }), "Stop the running turn first");
  assert.equal(doneDisabledReason({ kind: "plan", tone: "live" }), "Stop the running turn first");
});
