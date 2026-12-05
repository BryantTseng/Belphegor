import test from "node:test";
import assert from "node:assert/strict";

import {
  PREVIEW_CLOSE_DELAY_MS,
  PREVIEW_GRACE_PX,
  distanceToRect,
  isPointerNearPreview,
} from "../src/hoverIntent.ts";

/** A 100x50 rect with its left edge at `left`. */
function rect(left: number, top = 100, width = 100, height = 50) {
  return { left, top, right: left + width, bottom: top + height };
}

test("the grace constants match the interaction contract", () => {
  assert.equal(PREVIEW_CLOSE_DELAY_MS, 200);
  assert.equal(PREVIEW_GRACE_PX, 24);
});

test("distanceToRect is zero inside the rect", () => {
  assert.equal(distanceToRect(rect(100), 150, 125), 0);
});

test("distanceToRect is zero on every edge", () => {
  const r = rect(100);
  assert.equal(distanceToRect(r, 100, 100), 0); // top-left corner
  assert.equal(distanceToRect(r, 200, 100), 0); // top-right corner
  assert.equal(distanceToRect(r, 100, 150), 0); // bottom-left corner
  assert.equal(distanceToRect(r, 150, 100), 0); // top edge
  assert.equal(distanceToRect(r, 200, 125), 0); // right edge
});

test("distanceToRect measures straight-line distance outside", () => {
  const r = rect(100);
  assert.equal(distanceToRect(r, 110, 90), 10); // 10px above
  assert.equal(distanceToRect(r, 210, 125), 10); // 10px right
  assert.equal(distanceToRect(r, 110, 90), 10); // duplicate straight case
  // 60px right and 80px below the bottom-right corner -> 3-4-5 triangle.
  assert.equal(distanceToRect(r, 260, 230), 100);
});

test("a point inside the anchor node is near the preview", () => {
  assert.equal(isPointerNearPreview(rect(100), null, { x: 150, y: 125 }), true);
});

test("a point inside the popover is near the preview", () => {
  assert.equal(
    isPointerNearPreview(rect(100), rect(210), { x: 260, y: 125 }),
    true,
  );
});

test("a point far from the anchor but inside the popover grace margin is near", () => {
  const anchor = rect(100); // right edge at 200
  const popover = rect(500); // left edge at 500, far from the anchor
  // 480 is 280px from the anchor's right edge but only 20px from the popover.
  assert.equal(distanceToRect(anchor, 480, 125) > PREVIEW_GRACE_PX, true);
  assert.equal(isPointerNearPreview(anchor, popover, { x: 480, y: 125 }), true);
});

test("the 10px seam between the node and popover keeps the preview open", () => {
  const anchor = rect(100); // right edge at 200
  const popover = rect(210); // left edge at 210, a 10px gap
  assert.equal(isPointerNearPreview(anchor, popover, { x: 205, y: 125 }), true);
});

test("a point inside the grace margin is near, just beyond is not", () => {
  const anchor = rect(100); // right edge at 200
  assert.equal(isPointerNearPreview(anchor, null, { x: 220, y: 125 }), true); // 20px away
  assert.equal(isPointerNearPreview(anchor, null, { x: 224, y: 125 }), true); // exactly grace
  assert.equal(isPointerNearPreview(anchor, null, { x: 225, y: 125 }), false); // 25px away
});

test("a point far from both rects is not near", () => {
  assert.equal(
    isPointerNearPreview(rect(100), rect(210), { x: 900, y: 700 }),
    false,
  );
});

test("a null popover falls back to the anchor rect alone", () => {
  const anchor = rect(100);
  // Inside where the popover would have been, but outside the anchor grace zone.
  assert.equal(isPointerNearPreview(anchor, null, { x: 260, y: 125 }), false);
  assert.equal(isPointerNearPreview(anchor, undefined, { x: 150, y: 125 }), true);
});

test("a zero-size rect still works", () => {
  const point = { left: 300, top: 300, right: 300, bottom: 300 };
  assert.equal(distanceToRect(point, 300, 300), 0);
  assert.equal(distanceToRect(point, 310, 300), 10);
  assert.equal(isPointerNearPreview(point, null, { x: 315, y: 300 }), true);
  assert.equal(isPointerNearPreview(point, null, { x: 330, y: 300 }), false);
});

test("a custom grace value is honoured", () => {
  const anchor = rect(100);
  assert.equal(isPointerNearPreview(anchor, null, { x: 208, y: 125 }, 5), false);
  assert.equal(isPointerNearPreview(anchor, null, { x: 204, y: 125 }, 5), true);
  assert.equal(isPointerNearPreview(anchor, null, { x: 400, y: 125 }, 250), true);
});
