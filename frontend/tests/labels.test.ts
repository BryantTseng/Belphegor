import test from "node:test";
import assert from "node:assert/strict";

import {
  AUDITED_LABEL_RE,
  SYNTHETIC_LABEL_RE,
  isAuditLabel,
  isImmutableLabel,
  isPickableLabel,
  isSelectableLabel,
  isSyntheticLabel,
  pickableLabels,
  selectableLabels,
  selectedLabelPayload,
  unrepresentedLabels,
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

test("audit-status titles are matched case-insensitively", () => {
  for (const title of [
    "audited",
    "Audited",
    "AUDITED",
    "audit:security",
    "Audit:Secrets",
    "audit-request",
    "Audit-Request",
  ]) {
    assert.ok(AUDITED_LABEL_RE.test(title), `${title} should match the audit pattern`);
    assert.equal(isAuditLabel(title), true, `${title} should be an audit label`);
  }
  for (const title of [
    "audit",
    "auditing",
    "audited-by",
    "needs audit",
    "audits",
    "audit-requested",
  ]) {
    assert.equal(isAuditLabel(title), false, `${title} should not be an audit label`);
  }
});

test("the audit-request marker is filterable but never pickable", () => {
  const marker = label("request", "audit-request", "f85149");

  assert.equal(isSelectableLabel(marker), true);
  assert.equal(isPickableLabel(marker), false);
  assert.deepEqual(
    pickableLabels([label("agy", "agy"), marker]).map((item) => item.title),
    ["agy"],
  );
  assert.deepEqual(selectedLabelPayload([marker, label("a", "Alpha")], new Set(["request", "a"])), [
    { title: "Alpha" },
  ]);
});

test("pickableLabels keeps ordinary labels but drops audit status", () => {
  const board = [
    label("agy", "agy"),
    label("audited", "audited"),
    label("plan", "plan-first"),
    label("repo", "repo:kb-agent"),
    label("flag", "audit:security"),
  ];

  assert.deepEqual(
    pickableLabels(board).map((item) => item.title),
    ["agy", "plan-first", "repo:kb-agent"],
  );
  for (const title of ["plan-first", "repo:kb-agent", "agy"]) {
    assert.equal(isPickableLabel(label("x", title)), true, `${title} should be pickable`);
  }
  for (const title of ["audited", "audit:security"]) {
    assert.equal(isPickableLabel(label("x", title)), false, `${title} should not be pickable`);
  }
});

test("repo-prefixed labels are ordinary editable labels, not bridge-immutable", () => {
  assert.equal(isImmutableLabel("repo:kb-agent"), false);
  assert.equal(isImmutableLabel("audited"), true);
  assert.equal(isImmutableLabel("model:gpt-5"), true);
  assert.equal(isImmutableLabel("claude", "claude"), true);
  assert.equal(isImmutableLabel("Repo:Other"), false);
});

test("audit labels stay selectable for filtering but are not pickable", () => {
  const audited = label("audited", "audited");
  const flagged = label("flag", "audit:security");

  assert.equal(isSelectableLabel(audited), true);
  assert.equal(isSelectableLabel(flagged), true);
  assert.equal(isPickableLabel(audited), false);
  assert.equal(isPickableLabel(flagged), false);
});

test("selectedLabelPayload never sends audit-status labels", () => {
  const board = [
    label("audited", "audited", "4caf50"),
    label("a", "Alpha", "egg-yellow"),
    label("flag", "audit:security", "e53935"),
    label("model", "model:gpt-5", "red"),
  ];
  const payload = selectedLabelPayload(board, new Set(["audited", "a", "flag", "model"]));

  assert.deepEqual(payload, [{ title: "Alpha", color: "egg-yellow" }]);
});

test("pickableLabels does not mutate or reorder the board snapshot", () => {
  const board = [label("z", "Zeta"), label("a", "agy"), label("b", "Beta")];
  pickableLabels(board);

  assert.deepEqual(board.map((item) => item.id), ["z", "a", "b"]);
});

test("unrepresentedLabels hides labels already shown in the picker, keeping bridge-owned ones", () => {
  const card = [
    label("ai", "ai", "berry-red"),
    label("ses", "session:abc"),
    label("aud", "audited"),
    label("alpha", "Alpha"),
  ];
  const editable = [
    label("board-ai", "AI"),
    label("alpha", "alpha"),
    label("beta", "Beta"),
  ];

  assert.deepEqual(
    unrepresentedLabels(card, editable).map((item) => item.title),
    ["session:abc", "audited"],
  );
  assert.deepEqual(unrepresentedLabels([], editable), []);
  assert.deepEqual(unrepresentedLabels(card, []).map((item) => item.id), [
    "ai",
    "ses",
    "aud",
    "alpha",
  ]);
});
