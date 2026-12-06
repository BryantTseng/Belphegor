import test from "node:test";
import assert from "node:assert/strict";

import {
  activeFlagLabel,
  isActiveHighLevel,
  isCardLive,
  isQueued,
} from "../src/utils.ts";

test("isQueued recognizes only the queued flag", () => {
  assert.equal(isQueued("queued"), true);
  for (const active of ["run", "plan", "audit", null] as const) {
    assert.equal(isQueued(active), false, `${String(active)} is not queued`);
  }
});

test("isCardLive covers executing and queued cards", () => {
  for (const active of ["run", "plan", "audit", "queued"] as const) {
    assert.equal(isCardLive(active), true, `${active} should render as live`);
  }
  assert.equal(isCardLive(null), false);
});

test("activeFlagLabel renders queued as Queued", () => {
  assert.deepEqual(activeFlagLabel("queued"), { title: "Queued", text: "queued" });
});

test("isActiveHighLevel keeps plan live but excludes queued", () => {
  assert.equal(isActiveHighLevel("plan"), true);
  assert.equal(isActiveHighLevel("queued"), false);
  // Regression: run and audit stay in the executing-only predicate.
  assert.equal(isActiveHighLevel("run"), true);
  assert.equal(isActiveHighLevel("audit"), true);
  assert.equal(isActiveHighLevel(null), false);
});

test("queued cards keep the running-only predicate separate from card liveness", () => {
  // The sidebar dot / Running facet must not light up for a queued card, while
  // the tile still shows a live indicator.
  assert.equal(isActiveHighLevel("queued"), false);
  assert.equal(isCardLive("queued"), true);
});
