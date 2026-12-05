import test from "node:test";
import assert from "node:assert/strict";

import {
  PAN_EXEMPT_SELECTOR,
  PAN_THRESHOLD_PX,
  canStartBoardPan,
  exceedsPanThreshold,
} from "../src/pan.ts";

/**
 * Fake element whose `closest` matches only the exact selectors listed in
 * `tokens`. Matching whole comma-separated selectors (rather than substrings)
 * keeps e.g. the `a` exemption from accidentally matching `[data-no-pan]`.
 */
function targetMatching(...tokens: string[]): { closest: (selector: string) => unknown } {
  return {
    closest(selector: string): unknown {
      const selectors = selector.split(",").map((part) => part.trim());
      return tokens.some((token) => selectors.includes(token)) ? {} : null;
    },
  };
}

test("an empty column surface can start a pan", () => {
  assert.equal(canStartBoardPan(targetMatching()), true);
});

test("cards, drag handles, buttons, inputs and opt-out targets block a pan", () => {
  const blockers: Array<[string, object]> = [
    ["card", targetMatching(".kb-card")],
    ["drag handle", targetMatching(".kb-drag-handle")],
    ["button", targetMatching("button")],
    ["input", targetMatching("input")],
    ["textarea", targetMatching("textarea")],
    ["select", targetMatching("select")],
    ["label", targetMatching("label")],
    ["link", targetMatching("a")],
    ["role button", targetMatching("[role='button']")],
    ["role link", targetMatching("[role='link']")],
    ["role checkbox", targetMatching("[role='checkbox']")],
    ["contenteditable", targetMatching("[contenteditable='true']")],
    ["data-no-pan", targetMatching("[data-no-pan]")],
  ];
  for (const [name, target] of blockers) {
    assert.equal(canStartBoardPan(target as EventTarget), false, `${name} should block panning`);
  }
});

test("touch pointers never start a mouse-style pan", () => {
  assert.equal(canStartBoardPan(targetMatching(), { pointerType: "touch" }), false);
  assert.equal(canStartBoardPan(targetMatching(), { pointerType: "pen" }), true);
});

test("only the primary button starts a pan", () => {
  assert.equal(canStartBoardPan(targetMatching(), { button: 2 }), false);
  assert.equal(canStartBoardPan(targetMatching(), { button: 1 }), false);
  assert.equal(canStartBoardPan(targetMatching(), { button: 0 }), true);
});

test("modifier clicks do not start a pan", () => {
  assert.equal(canStartBoardPan(targetMatching(), { ctrlKey: true }), false);
  assert.equal(canStartBoardPan(targetMatching(), { metaKey: true }), false);
});

test("null targets and targets without closest are rejected", () => {
  assert.equal(canStartBoardPan(null), false);
  assert.equal(canStartBoardPan({} as EventTarget), false);
  assert.equal(canStartBoardPan({ closest: "not-a-function" } as unknown as EventTarget), false);
});

test("PAN_EXEMPT_SELECTOR lists every interactive exemption", () => {
  const selectors = PAN_EXEMPT_SELECTOR.split(",").map((part) => part.trim());
  for (const token of [
    "a",
    "button",
    "input",
    "textarea",
    "select",
    "label",
    "[contenteditable='true']",
    "[role='button']",
    "[role='link']",
    "[role='checkbox']",
    ".kb-card",
    ".kb-drag-handle",
    "[data-no-pan]",
  ]) {
    assert.ok(selectors.includes(token), `missing ${token}`);
  }
});

test("the default threshold is 5px and is inclusive", () => {
  assert.equal(PAN_THRESHOLD_PX, 5);
  assert.equal(exceedsPanThreshold(0, 4), false);
  assert.equal(exceedsPanThreshold(4, 0), false);
  assert.equal(exceedsPanThreshold(5, 0), true);
  assert.equal(exceedsPanThreshold(0, -5), true);
  assert.equal(exceedsPanThreshold(-5, 0), true);
});

test("a custom threshold is honored", () => {
  assert.equal(exceedsPanThreshold(0, 9, 10), false);
  assert.equal(exceedsPanThreshold(10, 0, 10), true);
  assert.equal(exceedsPanThreshold(0, -10, 10), true);
});
