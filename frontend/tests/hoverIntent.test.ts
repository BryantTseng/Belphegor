import test from "node:test";
import assert from "node:assert/strict";

import {
  PREVIEW_CLOSE_DELAY_MS,
  PREVIEW_GRACE_PX,
  distanceToRect,
  isPointerNearPreview,
  placePreview,
} from "../src/hoverIntent.ts";

/** A 100x50 rect with its left edge at `left`. */
function rect(left: number, top = 100, width = 100, height = 50) {
  return { left, top, right: left + width, bottom: top + height };
}

/** A viewport/container rect anchored at the origin. */
function box(width: number, height: number) {
  return { left: 0, top: 0, right: width, bottom: height };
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

// ---------------------------------------------------------------------------
// placePreview: hover-preview placement inside the drawer's graph area.
// ---------------------------------------------------------------------------

const GAP = 10;
const MARGIN = 8;

test("placePreview puts the preview to the right when it fits", () => {
  const anchor = rect(100, 100, 120, 50); // right = 220
  const placement = placePreview(anchor, box(1000, 800), null, {
    width: 200,
    height: 120,
  });

  assert.equal(placement.side, "right");
  assert.equal(placement.left, anchor.right + GAP);
  assert.equal(placement.top, anchor.top);
  assert.equal(placement.maxHeight, 800 - MARGIN - anchor.top);
});

test("a node at the right edge falls through to BELOW, not left over the graph", () => {
  const anchor = rect(850, 100, 100, 50); // right = 950, near the edge
  const placement = placePreview(anchor, box(1000, 800), null, {
    width: 200,
    height: 120,
  });

  // Regression for this card: the preview must not flip to the node's left.
  assert.equal(placement.side, "bottom");
  assert.equal(placement.top, anchor.bottom + GAP);
  // Right-aligned inside the container, not hanging off the right edge.
  assert.equal(placement.left, 1000 - MARGIN - 200);
  assert.notEqual(placement.left, anchor.left - GAP - 200);
  assert.ok(placement.top >= anchor.bottom);
});

test("when below does not fit the preview moves above the node", () => {
  const anchor = rect(850, 300, 100, 50); // bottom = 350 in a 400px viewport
  const placement = placePreview(anchor, box(1000, 400), null, {
    width: 200,
    height: 120,
  });

  assert.equal(placement.side, "top");
  assert.equal(placement.top, anchor.top - GAP - 120);
  assert.equal(placement.left, 1000 - MARGIN - 200);
  assert.equal(placement.maxHeight, 400 - MARGIN - placement.top);
});

test("a tiny viewport falls back to LEFT but stays inside the margins", () => {
  const anchor = rect(150, 60, 100, 50); // right = 250, bottom = 110
  const placement = placePreview(anchor, box(300, 200), null, {
    width: 100,
    height: 300,
  });

  assert.equal(placement.side, "left");
  assert.equal(placement.left, anchor.left - GAP - 100);
  assert.ok(placement.left >= MARGIN);
  assert.ok(placement.top >= MARGIN);
  assert.ok(placement.left + 100 <= 300 - MARGIN);
});

test("placePreview never returns a preview outside the container + margin", () => {
  const viewport = box(800, 600);
  const bounds = { left: 100, top: 50, right: 700, bottom: 550 };
  const width = 150;

  const anchors = [
    rect(120, 80), // right fits
    rect(600, 80), // falls below
    rect(600, 480), // only above fits, then clamped to the bottom margin
    rect(300, 300), // right fits
  ];

  for (const anchor of anchors) {
    const placement = placePreview(anchor, viewport, bounds, {
      width,
      height: 100,
    });
    assert.ok(placement.left >= bounds.left + MARGIN, `left for ${anchor.left}`);
    assert.ok(placement.top >= bounds.top + MARGIN, `top for ${anchor.left}`);
    assert.ok(
      placement.left + width <= bounds.right - MARGIN,
      `right for ${anchor.left}`,
    );
    assert.ok(
      placement.top <= bounds.bottom - MARGIN,
      `bottom for ${anchor.left}`,
    );
    assert.ok(placement.maxHeight >= 180, `maxHeight for ${anchor.left}`);
  }
});

test("bottom is preferred over left as a fallback", () => {
  const anchor = rect(600, 100, 100, 50); // right = 700
  const placement = placePreview(anchor, box(1000, 800), null, {
    width: 300,
    height: 120,
  });

  // Right would end at 1010 > 992; left would fit, but below is preferred.
  assert.equal(placement.side, "bottom");
  assert.equal(placement.top, anchor.bottom + GAP);
});

test("a zero height falls back to the minimum height", () => {
  const anchor = rect(100, 200, 120, 50); // top = 200
  const placement = placePreview(anchor, box(1000, 300), null, {
    width: 200,
    height: 0,
  });

  // Fallback height 180 clamps the top to 300 - 8 - 180.
  assert.equal(placement.side, "right");
  assert.equal(placement.top, 300 - MARGIN - 180);
  assert.equal(placement.maxHeight, 300 - MARGIN - placement.top);
});

test("custom gap and margin are honoured", () => {
  const anchor = rect(100, 100, 120, 50);
  const placement = placePreview(
    anchor,
    box(1000, 800),
    null,
    { width: 200, height: 120 },
    { gap: 20, margin: 20 },
  );

  assert.equal(placement.side, "right");
  assert.equal(placement.left, anchor.right + 20);
  assert.equal(placement.top, anchor.top);
  assert.equal(placement.maxHeight, 800 - 20 - anchor.top);
});

test("bounds narrower than the viewport constrain the placement", () => {
  const viewport = box(1000, 800);
  const bounds = { left: 0, top: 0, right: 400, bottom: 800 };
  const anchor = rect(300, 100, 100, 50); // right = 400
  const placement = placePreview(anchor, viewport, bounds, {
    width: 200,
    height: 120,
  });

  // Right needs 610px but the bounds only leave 392px: fall below and clamp.
  assert.equal(placement.side, "bottom");
  assert.equal(placement.left, 400 - MARGIN - 200);
  assert.equal(placement.left + 200, bounds.right - MARGIN);
  assert.equal(placement.maxHeight, 800 - MARGIN - placement.top);
});

test("an undefined bounds behaves like the full viewport", () => {
  const anchor = rect(100, 100, 120, 50);
  const placement = placePreview(anchor, box(1000, 800), undefined, {
    width: 200,
    height: 120,
  });

  assert.equal(placement.side, "right");
  assert.equal(placement.left, anchor.right + GAP);
});
