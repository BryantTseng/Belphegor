import test from "node:test";
import assert from "node:assert/strict";

import {
  SYNTHETIC_LABEL_RE,
  isSelectableLabel,
  isSyntheticLabel,
  selectableLabels,
  selectedLabelPayload,
} from "../src/labels.ts";
import type { CardLabel } from "../src/types.ts";

function label(id: string, title: string, color?: string | null): CardLabel {
  return { id, title, color };
}

test("synthetic label prefixes are matched case-insensitively", () => {
  assert.ok(SYNTHETIC_LABEL_RE.test("model:gpt-5"));
  assert.ok(SYNTHETIC_LABEL_RE.test("SESSION:abc"));
  assert.ok(SYNTHETIC_LABEL_RE.test("access:github"));

  for (const title of ["model:gpt-5", "Model:Sonnet", "session:abc", "Access:github"]) {
    assert.equal(isSyntheticLabel(title), true, `${title} should be synthetic`);
  }
});

test("ordinary board labels that merely contain a keyword stay selectable", () => {
  for (const title of ["agy", "modeling", "needs action", "authentication", "session", "access"]) {
    assert.equal(isSyntheticLabel(title), false, `${title} should be visible`);
    assert.equal(isSelectableLabel(label("l1", title)), true);
  }
});

test("selectableLabels preserves board order and filters synthetics", () => {
  const board = [
    label("model", "model:gpt-5"),
    label("a", "Alpha", "egg-yellow"),
    label("sess", "session:123"),
    label("b", "Beta"),
    label("acc", "access:github"),
    label("c", "Gamma", "#52b9d5"),
  ];

  assert.deepEqual(
    selectableLabels(board).map((item) => item.id),
    ["a", "b", "c"],
  );
  assert.deepEqual(
    selectableLabels(board).map((item) => item.title),
    ["Alpha", "Beta", "Gamma"],
  );
});

test("selectedLabelPayload keeps board order, not click order", () => {
  const board = [label("a", "Alpha", "egg-yellow"), label("b", "Beta", "red"), label("c", "Gamma")];
  const payload = selectedLabelPayload(board, new Set(["c", "a"]));

  assert.deepEqual(payload, [
    { title: "Alpha", color: "egg-yellow" },
    { title: "Gamma" },
  ]);
});

test("selectedLabelPayload ignores ids that are not on the board", () => {
  const board = [label("a", "Alpha", "red")];
  const payload = selectedLabelPayload(board, new Set(["a", "ghost", "another-missing"]));

  assert.deepEqual(payload, [{ title: "Alpha", color: "red" }]);
});

test("null and undefined colors are omitted; real colors are passed through", () => {
  const board = [
    label("null", "No color null", null),
    label("undefined", "No color undefined", undefined),
    label("hex", "Hex color", "#aabbcc"),
    label("named", "Named color", "berry-red"),
  ];
  const payload = selectedLabelPayload(
    board,
    new Set(["null", "undefined", "hex", "named"]),
  );

  assert.deepEqual(payload, [
    { title: "No color null" },
    { title: "No color undefined" },
    { title: "Hex color", color: "#aabbcc" },
    { title: "Named color", color: "berry-red" },
  ]);
  for (const item of payload.slice(0, 2)) {
    assert.equal("color" in item, false);
  }
});

test("selectedLabelPayload never sends synthetic labels", () => {
  const board = [
    label("model", "model:gpt-5", "red"),
    label("a", "Alpha", "egg-yellow"),
    label("session", "session:abc"),
  ];
  const payload = selectedLabelPayload(board, new Set(["model", "a", "session"]));

  assert.deepEqual(payload, [{ title: "Alpha", color: "egg-yellow" }]);
});

test("duplicate ids keep the first board occurrence", () => {
  const board = [
    label("a", "Alpha", "red"),
    label("a", "Alpha duplicate", "blue"),
    label("b", "Beta"),
  ];
  const payload = selectedLabelPayload(board, new Set(["a", "b"]));

  assert.deepEqual(payload, [{ title: "Alpha", color: "red" }, { title: "Beta" }]);
});

test("an empty selection produces an empty payload", () => {
  const board = [label("a", "Alpha", "red")];
  assert.deepEqual(selectedLabelPayload(board, new Set()), []);
  assert.deepEqual(selectedLabelPayload([], new Set(["a"])), []);
});
