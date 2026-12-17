import test from "node:test";
import assert from "node:assert/strict";

import {
  NEEDS_SEEN_PREF_PREFIX,
  isNeedsActionColumnName,
  isUnseenNeedsAction,
  markSeen,
  needsSeenPrefKey,
  parseSeen,
  readSeen,
  reconcileSeen,
  writeSeen,
} from "../src/needActionSeen.ts";
import { isNeedsActionColumn } from "../src/utils.ts";

type TestCard = { id: string; list_name?: string | null };

function card(id: string, list_name?: string | null): TestCard {
  return list_name === undefined ? { id } : { id, list_name };
}

test("needsSeenPrefKey is namespaced per board", () => {
  assert.equal(needsSeenPrefKey("board-1"), `${NEEDS_SEEN_PREF_PREFIX}board-1`);
  assert.equal(needsSeenPrefKey("board-1"), "kb.kanban.needsSeen.board-1");
  assert.notEqual(needsSeenPrefKey("board-1"), needsSeenPrefKey("board-2"));
  assert.ok(needsSeenPrefKey("board-2").startsWith(NEEDS_SEEN_PREF_PREFIX));
});

test("the mirrored needs-action column test stays in lockstep with utils", () => {
  const names = [
    "Need Action",
    "Needs Action",
    "🚩 Flagged",
    "Blocked",
    "need action",
    "To-Do",
    "Doing",
    "Done",
    "",
    null,
    undefined,
  ];
  for (const name of names) {
    assert.equal(isNeedsActionColumnName(name), isNeedsActionColumn(name), String(name));
  }
});

test("isUnseenNeedsAction is true only for unseen cards in needs-action columns", () => {
  const seen = new Set(["seen"]);

  assert.equal(isUnseenNeedsAction("fresh", "Need Action", seen), true);
  assert.equal(isUnseenNeedsAction("fresh", "Flagged", seen), true);
  assert.equal(isUnseenNeedsAction("fresh", "Blocked", seen), true);
  assert.equal(isUnseenNeedsAction("fresh", "Needs Action", new Set()), true);

  // Already seen: no blink even inside a needs-action column.
  assert.equal(isUnseenNeedsAction("seen", "Need Action", seen), false);
  // Anywhere else never blinks, seen or not.
  assert.equal(isUnseenNeedsAction("fresh", "To-Do", seen), false);
  assert.equal(isUnseenNeedsAction("fresh", "Doing", seen), false);
  assert.equal(isUnseenNeedsAction("fresh", null, seen), false);
  assert.equal(isUnseenNeedsAction("fresh", "", seen), false);
});

test("markSeen adds the card and returns a new set without mutating the input", () => {
  const before = new Set(["a"]);
  Object.freeze(before);

  const next = markSeen(before, "b");

  assert.notEqual(next, before);
  assert.deepEqual([...before], ["a"]);
  assert.deepEqual([...next].sort(), ["a", "b"]);
  assert.equal(isUnseenNeedsAction("b", "Need Action", next), false);

  // Marking an already seen card is idempotent.
  const again = markSeen(next, "b");
  assert.deepEqual([...again].sort(), ["a", "b"]);
  assert.notEqual(again, next);

  assert.deepEqual([...markSeen(new Set(), "only")], ["only"]);
});

test("reconcileSeen keeps only seen cards still in a needs-action column", () => {
  const seen = new Set(["still", "left", "moved-between", "deleted"]);
  Object.freeze(seen);
  const cards = [
    card("still", "Need Action"),
    card("left", "Doing"),
    card("moved-between", "🚩 Flagged"),
    card("fresh", "Blocked"),
  ];

  const next = reconcileSeen(seen, cards);

  assert.notEqual(next, seen);
  assert.deepEqual([...next].sort(), ["moved-between", "still"]);
  assert.deepEqual([...seen].sort(), ["deleted", "left", "moved-between", "still"]);
  // Unknown/deleted entries are dropped silently.
  assert.equal(next.has("deleted"), false);
  // Unseen needs-action cards are not added by reconciliation.
  assert.equal(next.has("fresh"), false);
});

test("leaving every needs-action column clears seen so re-entry blinks again", () => {
  const needs = [card("a", "Need Action"), card("b", "To-Do")];
  const seen = reconcileSeen(markSeen(new Set(), "a"), needs);
  assert.equal(isUnseenNeedsAction("a", "Need Action", seen), false);

  // Moving between needs-action columns keeps the card seen.
  const movedBetween = reconcileSeen(seen, [card("a", "Blocked"), card("b", "To-Do")]);
  assert.deepEqual([...movedBetween], ["a"]);
  assert.equal(isUnseenNeedsAction("a", "Blocked", movedBetween), false);

  // Leaving all needs-action columns clears the entry.
  const left = reconcileSeen(movedBetween, [card("a", "Doing"), card("b", "To-Do")]);
  assert.deepEqual([...left], []);
  assert.equal(isUnseenNeedsAction("a", "Need Action", left), true);

  // Re-entering is unseen again.
  const returned = reconcileSeen(left, [card("a", "Need Action")]);
  assert.deepEqual([...returned], []);
  assert.equal(isUnseenNeedsAction("a", "Need Action", returned), true);
});

test("reconcileSeen drops missing card ids and missing list names", () => {
  const seen = new Set(["a", "b"]);
  const next = reconcileSeen(seen, [card("a"), card("b", null)]);
  assert.deepEqual([...next], []);

  assert.deepEqual([...reconcileSeen(new Set(["x"]), [])], []);
  assert.deepEqual([...reconcileSeen(new Set(), [card("a", "Need Action")])], []);
});

test("parseSeen ignores null, garbage, non-arrays and odd entries", () => {
  assert.deepEqual([...parseSeen(null)], []);
  assert.deepEqual([...parseSeen("")], []);
  assert.deepEqual([...parseSeen("not json")], []);
  assert.deepEqual([...parseSeen("{oops")], []);
  assert.deepEqual([...parseSeen("{}")], []);
  assert.deepEqual([...parseSeen("null")], []);
  assert.deepEqual([...parseSeen("true")], []);
  assert.deepEqual([...parseSeen("42")], []);
  assert.deepEqual([...parseSeen('"a"')], []);

  assert.deepEqual([...parseSeen('["a","b"]')], ["a", "b"]);
  assert.deepEqual([...parseSeen('["a","a",""]')], ["a"]);
  assert.deepEqual([...parseSeen('["a",1,null,{"x":true},false,[]]')], ["a"]);
});

test("readSeen returns an empty set when window is unavailable (node:test)", () => {
  assert.equal(typeof window, "undefined");
  assert.deepEqual([...readSeen("board-1")], []);
  assert.deepEqual([...readSeen("")], []);
});

test("readSeen/writeSeen round-trip per board through localStorage", () => {
  const store = new Map<string, string>();
  const localStorage = {
    getItem: (key: string) => store.get(key) ?? null,
    setItem: (key: string, value: string) => void store.set(key, value),
  };
  const scope = globalThis as unknown as { window?: { localStorage: typeof localStorage } };
  scope.window = { localStorage };

  try {
    writeSeen("board-1", new Set(["a", "b"]));
    writeSeen("board-2", new Set(["c"]));

    assert.deepEqual([...readSeen("board-1")], ["a", "b"]);
    assert.deepEqual([...readSeen("board-2")], ["c"]);
    // Another board's key is never consulted.
    assert.deepEqual([...readSeen("board-3")], []);
    assert.equal(store.get("kb.kanban.needsSeen.board-1"), '["a","b"]');
    assert.equal(store.size, 2);

    // Overwriting replaces the stored value.
    writeSeen("board-1", new Set());
    assert.deepEqual([...readSeen("board-1")], []);
  } finally {
    delete scope.window;
  }
});

test("storage failures are swallowed by readSeen and writeSeen", () => {
  const scope = globalThis as unknown as { window?: { localStorage: unknown } };
  scope.window = {
    localStorage: {
      getItem: () => {
        throw new Error("denied");
      },
      setItem: () => {
        throw new Error("quota");
      },
    },
  };

  try {
    assert.deepEqual([...readSeen("board-1")], []);
    assert.doesNotThrow(() => writeSeen("board-1", new Set(["a"])));
  } finally {
    delete scope.window;
  }

  // A window without usable storage is treated as "nothing seen".
  scope.window = {};
  try {
    assert.deepEqual([...readSeen("board-1")], []);
    assert.doesNotThrow(() => writeSeen("board-1", new Set(["a"])));
  } finally {
    delete scope.window;
  }
});

test("readSeen discards corrupt persisted JSON", () => {
  const scope = globalThis as unknown as { window?: { localStorage: unknown } };
  scope.window = {
    localStorage: {
      getItem: (key: string) => (key === needsSeenPrefKey("board-1") ? "{{{broken" : null),
      setItem: () => {},
    },
  };

  try {
    assert.deepEqual([...readSeen("board-1")], []);
  } finally {
    delete scope.window;
  }
});
