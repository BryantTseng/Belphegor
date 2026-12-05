import test from "node:test";
import assert from "node:assert/strict";

import {
  EXPANDED_PADDING,
  MAX_EXPANDED_SCALE,
  MAX_INLINE_SCALE,
  MIN_GRAPH_SCALE,
  fitScale,
} from "../src/graphScale.ts";

test("the scale constants match the interaction contract", () => {
  assert.equal(MIN_GRAPH_SCALE, 0.4);
  assert.equal(MAX_INLINE_SCALE, 1);
  assert.equal(MAX_EXPANDED_SCALE, 1.5);
  assert.equal(EXPANDED_PADDING, 32);
});

test("width-only mode fits normal content to the available width", () => {
  assert.equal(fitScale({ availableWidth: 400, contentWidth: 800 }), 0.5);
  assert.equal(fitScale({ availableWidth: 600, contentWidth: 800 }), 0.75);
});

test("width-only mode never magnifies past the inline 100% cap", () => {
  assert.equal(fitScale({ availableWidth: 1600, contentWidth: 800 }), 1);
  // An explicit maxScale still caps the result.
  assert.equal(
    fitScale({ availableWidth: 1600, contentWidth: 800, maxScale: 1.2 }),
    1.2,
  );
});

test("contain mode is limited by the shorter ratio (height here)", () => {
  assert.equal(
    fitScale({
      availableWidth: 800,
      contentWidth: 400,
      availableHeight: 600,
      contentHeight: 1200,
    }),
    0.5,
  );
});

test("contain mode is limited by width when width is the tighter axis", () => {
  assert.equal(
    fitScale({
      availableWidth: 400,
      contentWidth: 800,
      availableHeight: 2000,
      contentHeight: 400,
    }),
    0.5,
  );
});

test("expanded mode may magnify a small graph up to 1.5x", () => {
  assert.equal(
    fitScale({
      availableWidth: 900,
      contentWidth: 400,
      availableHeight: 700,
      contentHeight: 400,
      maxScale: MAX_EXPANDED_SCALE,
    }),
    1.5,
  );
});

test("very large content floors at the minimum scale", () => {
  assert.equal(
    fitScale({ availableWidth: 800, contentWidth: 100000 }),
    MIN_GRAPH_SCALE,
  );
  assert.equal(
    fitScale({
      availableWidth: 800,
      contentWidth: 800,
      availableHeight: 600,
      contentHeight: 60000,
    }),
    MIN_GRAPH_SCALE,
  );
});

test("zero or negative dimensions fall back to 1", () => {
  assert.equal(fitScale({ availableWidth: 0, contentWidth: 800 }), 1);
  assert.equal(fitScale({ availableWidth: 800, contentWidth: 0 }), 1);
  assert.equal(fitScale({ availableWidth: -10, contentWidth: 800 }), 1);
  assert.equal(fitScale({ availableWidth: 800, contentWidth: -10 }), 1);
  assert.equal(
    fitScale({
      availableWidth: 800,
      contentWidth: 400,
      availableHeight: 0,
      contentHeight: 400,
    }),
    1,
  );
  assert.equal(
    fitScale({
      availableWidth: 800,
      contentWidth: 400,
      availableHeight: 600,
      contentHeight: 0,
    }),
    1,
  );
});

test("omitted height keeps width-only behaviour even for tall content", () => {
  assert.equal(
    fitScale({ availableWidth: 400, contentWidth: 800, contentHeight: 5000 }),
    0.5,
  );
  assert.equal(
    fitScale({ availableWidth: 400, contentWidth: 800, availableHeight: 5000 }),
    0.5,
  );
});

test("a custom minimum scale is honoured", () => {
  assert.equal(
    fitScale({ availableWidth: 800, contentWidth: 100000, minScale: 0.2 }),
    0.2,
  );
  assert.equal(
    fitScale({ availableWidth: 800, contentWidth: 100000, minScale: 0.25 }),
    0.25,
  );
});

test("results are always finite numbers, never NaN or Infinity", () => {
  const results = [
    fitScale({ availableWidth: 800, contentWidth: 400 }),
    fitScale({ availableWidth: 0, contentWidth: 400 }),
    fitScale({ availableWidth: 400, contentWidth: 0 }),
    fitScale({
      availableWidth: 800,
      contentWidth: 400,
      availableHeight: 600,
      contentHeight: 300,
      maxScale: MAX_EXPANDED_SCALE,
    }),
    fitScale({ availableWidth: 800, contentWidth: 100000 }),
  ];

  for (const value of results) {
    assert.equal(Number.isFinite(value), true);
    assert.equal(Number.isNaN(value), false);
  }

  const degenerate = [
    fitScale({ availableWidth: Number.NaN, contentWidth: 400 }),
    fitScale({ availableWidth: 400, contentWidth: Number.NaN }),
    fitScale({ availableWidth: Number.POSITIVE_INFINITY, contentWidth: 400 }),
    fitScale({ availableWidth: 400, contentWidth: Number.POSITIVE_INFINITY }),
    fitScale({ availableWidth: Number.NEGATIVE_INFINITY, contentWidth: 400 }),
    fitScale({ availableWidth: 400, contentWidth: Number.NEGATIVE_INFINITY }),
    fitScale({
      availableWidth: 800,
      contentWidth: 400,
      availableHeight: Number.NaN,
      contentHeight: 400,
    }),
    fitScale({
      availableWidth: 800,
      contentWidth: 400,
      availableHeight: Number.POSITIVE_INFINITY,
      contentHeight: 400,
    }),
  ];

  for (const value of degenerate) {
    assert.equal(value, 1);
  }
});
