import test from "node:test";
import assert from "node:assert/strict";

import {
  MAX_ZOOM,
  MIN_ZOOM,
  ZOOM_STEP,
  clampZoom,
  stepZoom,
  toggleZoom,
  zoomFromWheel,
} from "../src/imageZoom.ts";

test("the zoom constants match the interaction contract", () => {
  assert.equal(MIN_ZOOM, 0.2);
  assert.equal(MAX_ZOOM, 8);
  assert.equal(ZOOM_STEP, 1.15);
});

test("clampZoom keeps in-range values and bounds the extremes", () => {
  assert.equal(clampZoom(1), 1);
  assert.equal(clampZoom(2.5), 2.5);
  assert.equal(clampZoom(0.05), MIN_ZOOM);
  assert.equal(clampZoom(0), MIN_ZOOM);
  assert.equal(clampZoom(-3), MIN_ZOOM);
  assert.equal(clampZoom(12), MAX_ZOOM);
  assert.equal(clampZoom(MAX_ZOOM), MAX_ZOOM);
  assert.equal(clampZoom(MIN_ZOOM), MIN_ZOOM);
});

test("clampZoom falls back to 1 for non-finite input", () => {
  assert.equal(clampZoom(Number.NaN), 1);
  assert.equal(clampZoom(Number.POSITIVE_INFINITY), 1);
  assert.equal(clampZoom(Number.NEGATIVE_INFINITY), 1);
});

test("stepZoom multiplies in and divides out by ZOOM_STEP", () => {
  assert.equal(stepZoom(1, "in"), ZOOM_STEP);
  assert.equal(stepZoom(1, "out"), 1 / ZOOM_STEP);
  assert.equal(stepZoom(2, "in"), 2 * ZOOM_STEP);
  assert.equal(stepZoom(2, "out"), 2 / ZOOM_STEP);
});

test("stepZoom never escapes the supported bounds", () => {
  assert.equal(stepZoom(MAX_ZOOM, "in"), MAX_ZOOM);
  assert.equal(stepZoom(MAX_ZOOM / ZOOM_STEP, "in"), MAX_ZOOM);
  assert.equal(stepZoom(MIN_ZOOM, "out"), MIN_ZOOM);
  assert.equal(stepZoom(MIN_ZOOM * ZOOM_STEP, "out"), MIN_ZOOM);
  assert.equal(stepZoom(1000, "in"), MAX_ZOOM);
  assert.equal(stepZoom(0, "out"), MIN_ZOOM);
});

test("stepZoom recovers from non-finite input via the clamp fallback", () => {
  assert.equal(stepZoom(Number.NaN, "in"), ZOOM_STEP);
  assert.equal(stepZoom(Number.POSITIVE_INFINITY, "in"), ZOOM_STEP);
  assert.equal(stepZoom(Number.NEGATIVE_INFINITY, "out"), 1 / ZOOM_STEP);
});

test("toggleZoom goes 1 <-> 2 and treats >1.05 as enlarged", () => {
  assert.equal(toggleZoom(1), 2);
  assert.equal(toggleZoom(1.05), 2);
  assert.equal(toggleZoom(1.06), 1);
  assert.equal(toggleZoom(2), 1);
  assert.equal(toggleZoom(MAX_ZOOM), 1);
  assert.equal(toggleZoom(MIN_ZOOM), 2);
});

test("zoomFromWheel zooms in on negative deltaY and out otherwise", () => {
  assert.equal(zoomFromWheel(1, -100), ZOOM_STEP);
  assert.equal(zoomFromWheel(1, 100), 1 / ZOOM_STEP);
  assert.equal(zoomFromWheel(1, 0), 1 / ZOOM_STEP);
  assert.equal(zoomFromWheel(MAX_ZOOM, -1), MAX_ZOOM);
  assert.equal(zoomFromWheel(MIN_ZOOM, 1), MIN_ZOOM);
  assert.equal(zoomFromWheel(Number.NaN, -1), ZOOM_STEP);
});
