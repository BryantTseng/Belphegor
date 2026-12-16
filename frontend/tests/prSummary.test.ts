import test from "node:test";
import assert from "node:assert/strict";

import { olderPrLinks, primaryPrLink } from "../src/prSummary.ts";
import type { PrLink } from "../src/types.ts";

function pr(url: string, extra: Partial<PrLink> = {}): PrLink {
  return { url, ...extra };
}

test("single link is primary with no older links", () => {
  const links = [pr("https://example.test/pr/1", { repo: "o/r", number: 1 })];
  assert.deepEqual(primaryPrLink(links), links[0]);
  assert.deepEqual(olderPrLinks(links), []);
});

test("open PR outranks a higher-numbered merged PR", () => {
  const merged = pr("https://example.test/pr/2", { repo: "o/r", number: 2, state: "merged" });
  const open = pr("https://example.test/pr/1", { repo: "o/r", number: 1, state: "OPEN" });
  assert.deepEqual(primaryPrLink([merged, open]), open);
  assert.deepEqual(olderPrLinks([merged, open]), [merged]);
});

test("highest number comes first within the same state", () => {
  const a = pr("https://example.test/pr/3", { repo: "o/r", number: 3, state: "open" });
  const b = pr("https://example.test/pr/10", { repo: "o/r", number: 10, state: "open" });
  const c = pr("https://example.test/pr/7", { repo: "o/r", number: 7, state: "open" });
  assert.deepEqual(
    olderPrLinks([a, b, c]).length,
    2,
  );
  assert.deepEqual(primaryPrLink([a, b, c]), b);
  assert.deepEqual(olderPrLinks([a, b, c]), [c, a]);
});

test("non-numeric or missing numbers sort last, preserving input order", () => {
  const numeric = pr("https://example.test/pr/5", { number: 5, state: "merged" });
  const bogus = pr("https://example.test/pr/x", { number: "abc", state: "merged" });
  const missing = pr("https://example.test/pr/y", { state: "merged" });
  const later = pr("https://example.test/pr/9", { number: "9", state: "merged" });
  assert.equal(primaryPrLink([bogus, missing, numeric, later]), later);
  assert.deepEqual(
    [primaryPrLink([bogus, missing, numeric]), ...olderPrLinks([bogus, missing, numeric])],
    [numeric, bogus, missing],
  );
});

test("deduplicates by repo and number, keeping the first occurrence", () => {
  const first = pr("https://example.test/pr/4", { repo: "o/r", number: 4, state: "open", label: "first" });
  const dup = pr("https://other.test/pr/4", { repo: "o/r", number: "4", state: "open", label: "dup" });
  assert.equal(primaryPrLink([first, dup]), first);
  assert.deepEqual(olderPrLinks([first, dup]), []);
});

test("deduplicates by normalized url when repo or number is missing", () => {
  const first = pr("  https://example.test/pr/8  ", { label: "first" });
  const dup = pr("https://example.test/pr/8", { label: "dup" });
  assert.equal(primaryPrLink([first, dup]), first);
  assert.deepEqual(olderPrLinks([first, dup]), []);
});

test("input array and link objects are not mutated", () => {
  const a = pr("https://example.test/pr/1", { repo: "o/r", number: 1, state: "merged" });
  const b = pr("https://example.test/pr/2", { repo: "o/r", number: 2, state: "open" });
  const links = [a, b];
  const snapshot = links.slice();
  primaryPrLink(links);
  olderPrLinks(links);
  assert.deepEqual(links, snapshot);
  assert.equal(links[0], a);
  assert.equal(links[1], b);
});
