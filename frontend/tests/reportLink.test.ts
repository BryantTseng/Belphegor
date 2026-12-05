import test from "node:test";
import assert from "node:assert/strict";

import { reportLinkTarget } from "../src/utils.ts";

// The browser supplies window.location.origin; emulate it so the relative
// cases resolve exactly as they do in the console.
(globalThis as unknown as { window: unknown }).window = {
  location: { origin: "https://console.example.test" },
};

test("relative report links expose their comment id", () => {
  assert.deepEqual(reportLinkTarget("/report?t=123&c=456&s=abc"), { commentId: "456" });
});

test("absolute public-host report links expose their comment id", () => {
  assert.deepEqual(
    reportLinkTarget("https://reports.example.test/report?t=123&c=789&s=abc"),
    { commentId: "789" },
  );
});

test("report links without a comment id return a null comment id", () => {
  assert.deepEqual(reportLinkTarget("/report?t=123&s=abc"), { commentId: null });
  assert.deepEqual(reportLinkTarget("/report?t=123&c=&s=abc"), { commentId: null });
});

test("other pages are not treated as report links", () => {
  assert.equal(reportLinkTarget("/reports?c=456"), null);
  assert.equal(reportLinkTarget("/board/report?c=456"), null);
  assert.equal(reportLinkTarget("https://example.test/reporting?c=456"), null);
});

test("non-http schemes and ordinary links are rejected", () => {
  assert.equal(reportLinkTarget("javascript:alert(1)"), null);
  assert.equal(reportLinkTarget("mailto:someone@example.test"), null);
  assert.equal(reportLinkTarget("https://example.test/some/page"), null);
  assert.equal(reportLinkTarget("#report?c=456"), null);
});

test("empty hrefs are rejected", () => {
  assert.equal(reportLinkTarget(""), null);
  assert.equal(reportLinkTarget(null), null);
  assert.equal(reportLinkTarget(undefined), null);
});
