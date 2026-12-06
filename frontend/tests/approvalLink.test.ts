import test from "node:test";
import assert from "node:assert/strict";

import { approvalLinkTarget } from "../src/utils.ts";

// The browser supplies window.location.origin; emulate it so relative links
// resolve exactly as they do in the console.
(globalThis as unknown as { window: unknown }).window = {
  location: { origin: "https://console.example.test" },
};

test("access approve links expose card, comment, action and items", () => {
  assert.deepEqual(approvalLinkTarget("/access?t=123&c=456&a=approve&i=gh,aws&s=abc"), {
    kind: "access",
    cardId: "123",
    commentId: "456",
    action: "approve",
    items: ["gh", "aws"],
  });
});

test("access deny links are recognized", () => {
  assert.deepEqual(approvalLinkTarget("/access?t=123&c=456&a=deny&i=azure&s=abc"), {
    kind: "access",
    cardId: "123",
    commentId: "456",
    action: "deny",
    items: ["azure"],
  });
});

test("absolute public-host access links are accepted regardless of host", () => {
  assert.deepEqual(
    approvalLinkTarget("https://bridge.example.test/access?t=9&c=8&a=approve&i=gh&s=abc"),
    { kind: "access", cardId: "9", commentId: "8", action: "approve", items: ["gh"] },
  );
});

test("access links without items yield an empty item list", () => {
  assert.deepEqual(approvalLinkTarget("/access?t=1&c=2&a=deny&i=&s=abc"), {
    kind: "access",
    cardId: "1",
    commentId: "2",
    action: "deny",
    items: [],
  });
  assert.deepEqual(approvalLinkTarget("/access?t=1&c=2&a=deny&s=abc"), {
    kind: "access",
    cardId: "1",
    commentId: "2",
    action: "deny",
    items: [],
  });
});

test("proceed links expose card and comment", () => {
  assert.deepEqual(approvalLinkTarget("/proceed?t=123&c=456&s=abc"), {
    kind: "proceed",
    cardId: "123",
    commentId: "456",
  });
  assert.deepEqual(
    approvalLinkTarget("https://bridge.example.test/proceed?t=7&c=8&s=abc"),
    { kind: "proceed", cardId: "7", commentId: "8" },
  );
});

test("unrelated URLs are not treated as approval links", () => {
  assert.equal(approvalLinkTarget("/report?t=123&c=456&s=abc"), null);
  assert.equal(approvalLinkTarget("/access-other?t=1&c=2&a=approve"), null);
  assert.equal(approvalLinkTarget("/board/access?t=1&c=2&a=approve"), null);
  assert.equal(approvalLinkTarget("https://example.test/approvals?t=1&c=2"), null);
  assert.equal(approvalLinkTarget("#access?t=1&c=2&a=approve"), null);
});

test("malformed and non-http URLs are rejected", () => {
  assert.equal(approvalLinkTarget("http://["), null);
  assert.equal(approvalLinkTarget("javascript:alert(1)"), null);
  assert.equal(approvalLinkTarget("mailto:someone@example.test"), null);
  assert.equal(approvalLinkTarget(""), null);
  assert.equal(approvalLinkTarget(null), null);
  assert.equal(approvalLinkTarget(undefined), null);
});

test("missing or invalid parameters are rejected", () => {
  assert.equal(approvalLinkTarget("/access?c=2&a=approve"), null);
  assert.equal(approvalLinkTarget("/access?t=1&a=approve"), null);
  assert.equal(approvalLinkTarget("/access?t=1&c=2"), null);
  assert.equal(approvalLinkTarget("/access?t=1&c=2&a=maybe"), null);
  assert.equal(approvalLinkTarget("/access?t=&c=2&a=approve"), null);
  assert.equal(approvalLinkTarget("/proceed?t=1"), null);
  assert.equal(approvalLinkTarget("/proceed?c=2"), null);
  assert.equal(approvalLinkTarget("/proceed?t=&c="), null);
});
