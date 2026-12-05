import test from "node:test";
import assert from "node:assert/strict";

import { isAtScrollBottom } from "../src/utils.ts";

/** Build scroll metrics from the distance between the viewport bottom and content bottom. */
function metrics(gap: number) {
  const clientHeight = 400;
  const scrollHeight = 1000;
  return {
    scrollHeight,
    clientHeight,
    scrollTop: scrollHeight - clientHeight - gap,
  };
}

test("isAtScrollBottom is true when the container is exactly at the bottom", () => {
  assert.equal(isAtScrollBottom(metrics(0)), true);
});

test("isAtScrollBottom is true 63px from the bottom", () => {
  assert.equal(isAtScrollBottom(metrics(63)), true);
});

test("the 64px threshold is exclusive", () => {
  assert.equal(isAtScrollBottom(metrics(64)), false);
});

test("isAtScrollBottom is false 65px from the bottom", () => {
  assert.equal(isAtScrollBottom(metrics(65)), false);
});

test("overscrolling past the bottom still counts as at-bottom", () => {
  assert.equal(isAtScrollBottom(metrics(-120)), true);
});

test("a custom threshold is honoured", () => {
  assert.equal(isAtScrollBottom(metrics(100), 120), true);
  assert.equal(isAtScrollBottom(metrics(100), 80), false);
});
