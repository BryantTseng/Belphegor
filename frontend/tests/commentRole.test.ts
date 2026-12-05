import test from "node:test";
import assert from "node:assert/strict";

import { commentRole } from "../src/utils.ts";

test("agent comments are always the Agent lane, even when the viewer owns the key", () => {
  const role = commentRole({ is_bot: true, is_self: false });
  assert.deepEqual(role, { isSelf: false, isAgent: true, label: "Agent" });
});

test("an admin/bot identity collision still resolves to Agent, not You", () => {
  // Single-key mode: the bot posts through the admin account, so both flags are true.
  const role = commentRole({ is_bot: true, is_self: true });
  assert.deepEqual(role, { isSelf: false, isAgent: true, label: "Agent" });
});

test("resolved self comments are You", () => {
  const role = commentRole({ is_bot: false, is_self: true });
  assert.deepEqual(role, { isSelf: true, isAgent: false, label: "You" });
});

test("resolved other humans are neither You nor Agent", () => {
  const role = commentRole({ is_bot: false, is_self: false });
  assert.deepEqual(role, { isSelf: false, isAgent: false, label: "Human" });
});

test("legacy non-bot comments without is_self fall back to You", () => {
  for (const is_self of [null, undefined]) {
    const role = commentRole({ is_bot: false, is_self });
    assert.deepEqual(role, { isSelf: true, isAgent: false, label: "You" });
  }
});

test("legacy bot comments without is_self still resolve to Agent", () => {
  for (const is_self of [null, undefined]) {
    const role = commentRole({ is_bot: true, is_self });
    assert.deepEqual(role, { isSelf: false, isAgent: true, label: "Agent" });
  }
});
