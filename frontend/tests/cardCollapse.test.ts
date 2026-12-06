import test from "node:test";
import assert from "node:assert/strict";

import {
  COLLAPSE_PREF_PREFIX,
  collapsePrefKey,
  isCardCollapsed,
  isDoneColumn,
  normalizeOverrides,
  parseOverrides,
  pruneOverrides,
  readOverrides,
  setColumnOverrides,
  toggleCardOverride,
  writeOverrides,
} from "../src/cardCollapse.ts";
import type { BoardColumn } from "../src/types.ts";

function column(name: string, type: string | null = "active"): BoardColumn {
  return { id: name.toLowerCase(), name, type };
}

function ids(map: Record<string, boolean>): string[] {
  return Object.keys(map).sort();
}

test("isDoneColumn follows stageKey for names and closed columns", () => {
  assert.equal(isDoneColumn(column("Done")), true);
  assert.equal(isDoneColumn(column("Completed")), true);
  assert.equal(isDoneColumn(column("Complete", null)), true);
  assert.equal(isDoneColumn(column("Shipped", "closed")), true);
  // A closed column is Done regardless of its display name.
  assert.equal(isDoneColumn(column("Archive", "closed")), true);
  // Leading/trailing/case noise is normalised by stageKey.
  assert.equal(isDoneColumn(column("  DONE  ")), true);

  assert.equal(isDoneColumn(column("Doing")), false);
  assert.equal(isDoneColumn(column("To-Do")), false);
  assert.equal(isDoneColumn(column("Need Action")), false);
  assert.equal(isDoneColumn(column("Backlog", null)), false);
  assert.equal(isDoneColumn(column("Shipped", "active")), false);
});

test("cards default to collapsed in Done and expanded elsewhere", () => {
  const overrides = {};

  assert.equal(isCardCollapsed("card-1", true, overrides), true);
  assert.equal(isCardCollapsed("card-1", false, overrides), false);
  // No override means the column default, not a lookup miss.
  assert.equal(isCardCollapsed("unknown", true, overrides), true);
  assert.equal(isCardCollapsed("unknown", false, overrides), false);
});

test("an explicit override beats the column default", () => {
  // Expanded Done card.
  assert.equal(isCardCollapsed("done-card", true, { "done-card": false }), false);
  // Collapsed non-Done card.
  assert.equal(isCardCollapsed("active-card", false, { "active-card": true }), true);
  // Overrides do not leak across cards.
  assert.equal(isCardCollapsed("other", true, { "done-card": false }), true);
});

test("toggleCardOverride returns a new map without mutating the input", () => {
  const overrides = { keep: true };
  Object.freeze(overrides);

  const next = toggleCardOverride(overrides, "card-1", true);

  assert.notEqual(next, overrides);
  assert.deepEqual(overrides, { keep: true });
  assert.deepEqual(next, { keep: true, "card-1": false });
  assert.equal(isCardCollapsed("card-1", true, next), false);
});

test("toggling a Done card twice returns to the default and drops the key", () => {
  const once = toggleCardOverride({}, "card-1", true);
  assert.deepEqual(once, { "card-1": false });

  const twice = toggleCardOverride(once, "card-1", true);
  // Back at the column default: no redundant override is persisted.
  assert.deepEqual(twice, {});
  assert.deepEqual(ids(twice), []);
  assert.equal("card-1" in twice, false);
  assert.equal(isCardCollapsed("card-1", true, twice), true);
});

test("toggling a non-Done card twice returns to the default and drops the key", () => {
  const once = toggleCardOverride({}, "card-1", false);
  assert.deepEqual(once, { "card-1": true });

  const twice = toggleCardOverride(once, "card-1", false);
  assert.deepEqual(twice, {});
  assert.equal("card-1" in twice, false);
  assert.equal(isCardCollapsed("card-1", false, twice), false);
});

test("toggling preserves overrides for other cards", () => {
  const overrides = { a: true, b: false };
  const afterA = toggleCardOverride(overrides, "a", false);

  // "a" was explicitly collapsed; the flip expands it, which is the non-Done
  // default, so the entry is dropped while "b" survives untouched.
  assert.deepEqual(afterA, { b: false });
  assert.deepEqual(overrides, { a: true, b: false });
});

test("setColumnOverrides applies every listed id and keeps unrelated ones", () => {
  const overrides = { untouched: true, listed: false };
  Object.freeze(overrides);

  const collapsed = setColumnOverrides(overrides, ["a", "listed"], true);
  assert.notEqual(collapsed, overrides);
  assert.deepEqual(collapsed, { untouched: true, listed: true, a: true });
  assert.deepEqual(overrides, { untouched: true, listed: false });

  const expanded = setColumnOverrides(collapsed, ["a", "listed"], false);
  assert.deepEqual(expanded, { untouched: true, listed: false, a: false });
  assert.deepEqual(collapsed, { untouched: true, listed: true, a: true });

  // An empty column is a no-op apart from the fresh object.
  const same = setColumnOverrides(expanded, [], true);
  assert.deepEqual(same, expanded);
  assert.notEqual(same, expanded);
});

test("pruneOverrides drops stale ids and keeps the live ones", () => {
  const overrides = { keep1: true, stale: false, keep2: false };

  const pruned = pruneOverrides(overrides, ["keep1", "keep2", "not-present"]);

  assert.deepEqual(pruned, { keep1: true, keep2: false });
  assert.deepEqual(overrides, { keep1: true, stale: false, keep2: false });
  assert.notEqual(pruned, overrides);

  // Pruning to nothing still returns a plain object.
  assert.deepEqual(pruneOverrides(overrides, []), {});
});

test("parseOverrides ignores null, garbage, arrays and non-booleans", () => {
  assert.deepEqual(parseOverrides(null), {});
  assert.deepEqual(parseOverrides(""), {});
  assert.deepEqual(parseOverrides("not json"), {});
  assert.deepEqual(parseOverrides("{oops"), {});
  assert.deepEqual(parseOverrides("[]"), {});
  assert.deepEqual(parseOverrides("[true,false]"), {});
  assert.deepEqual(parseOverrides("null"), {});
  assert.deepEqual(parseOverrides("true"), {});
  assert.deepEqual(parseOverrides("42"), {});

  assert.deepEqual(parseOverrides('{"a":true,"b":"yes","c":1,"d":null,"e":false}'), {
    a: true,
    e: false,
  });
  assert.deepEqual(parseOverrides("{}"), {});
});

test("parseOverrides keeps only the booleans of a mixed object", () => {
  const raw = JSON.stringify({ collapsed: true, open: false, nested: { x: true }, list: [] });
  assert.deepEqual(parseOverrides(raw), { collapsed: true, open: false });
});

test("collapsePrefKey is namespaced per board", () => {
  assert.equal(collapsePrefKey("board-1"), `${COLLAPSE_PREF_PREFIX}board-1`);
  assert.equal(collapsePrefKey("board-1"), "kb.kanban.collapsed.board-1");
  assert.notEqual(collapsePrefKey("board-1"), collapsePrefKey("board-2"));
  assert.ok(collapsePrefKey("board-2").startsWith(COLLAPSE_PREF_PREFIX));
});

test("readOverrides returns {} when window is unavailable (node:test)", () => {
  assert.equal(typeof window, "undefined");
  assert.deepEqual(readOverrides("board-1"), {});
  assert.deepEqual(readOverrides(""), {});
});

test("readOverrides/writeOverrides round-trip per board through localStorage", () => {
  const store = new Map<string, string>();
  const localStorage = {
    getItem: (key: string) => store.get(key) ?? null,
    setItem: (key: string, value: string) => void store.set(key, value),
  };
  const scope = globalThis as unknown as { window?: { localStorage: typeof localStorage } };
  scope.window = { localStorage };

  try {
    writeOverrides("board-1", { a: true, b: false });
    writeOverrides("board-2", { c: true });

    assert.deepEqual(readOverrides("board-1"), { a: true, b: false });
    assert.deepEqual(readOverrides("board-2"), { c: true });
    // Another board's key is never consulted.
    assert.deepEqual(readOverrides("board-3"), {});
    assert.equal(store.get("kb.kanban.collapsed.board-1"), '{"a":true,"b":false}');
    assert.equal(store.size, 2);

    // Overwriting replaces the stored value.
    writeOverrides("board-1", {});
    assert.deepEqual(readOverrides("board-1"), {});
  } finally {
    delete scope.window;
  }
});

test("storage failures are swallowed by readOverrides and writeOverrides", () => {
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
    assert.deepEqual(readOverrides("board-1"), {});
    assert.doesNotThrow(() => writeOverrides("board-1", { a: true }));
  } finally {
    delete scope.window;
  }

  // A window without usable storage is treated as "no preferences".
  scope.window = {};
  try {
    assert.deepEqual(readOverrides("board-1"), {});
    assert.doesNotThrow(() => writeOverrides("board-1", { a: true }));
  } finally {
    delete scope.window;
  }
});

test("readOverrides discards corrupt persisted JSON", () => {
  const scope = globalThis as unknown as { window?: { localStorage: unknown } };
  scope.window = {
    localStorage: {
      getItem: (key: string) => (key === collapsePrefKey("board-1") ? "{{{broken" : null),
      setItem: () => {},
    },
  };

  try {
    assert.deepEqual(readOverrides("board-1"), {});
  } finally {
    delete scope.window;
  }
});

test("moving a card between columns re-applies each column's default", () => {
  const doing = column("Doing");
  const done = column("Done");
  // No explicit override for the moving card.
  const overrides = {};

  // While in Doing it renders expanded...
  assert.equal(isCardCollapsed("card-1", isDoneColumn(doing), overrides), false);
  // ...and after the move into Done it renders collapsed, same state map.
  assert.equal(isCardCollapsed("card-1", isDoneColumn(done), overrides), true);
  // Moving back expands it again: the default follows the column.
  assert.equal(isCardCollapsed("card-1", isDoneColumn(doing), overrides), false);

  // An explicit override travels with the card across columns.
  const pinned = toggleCardOverride({}, "card-1", false); // explicitly collapsed
  assert.equal(isCardCollapsed("card-1", isDoneColumn(doing), pinned), true);
  assert.equal(isCardCollapsed("card-1", isDoneColumn(done), pinned), true);
});

test("normalizeOverrides drops values that restate the column default", () => {
  const cards = [
    { id: "done-card", doneColumn: true },
    { id: "doing-card", doneColumn: false },
  ];

  // true means collapsed, so it is redundant in Done and false is redundant in
  // any other column: neither is a real disagreement.
  assert.deepEqual(
    normalizeOverrides({ "done-card": true, "doing-card": false }, cards),
    {},
  );
  assert.equal(isCardCollapsed("done-card", true, {}), true);
  assert.equal(isCardCollapsed("doing-card", false, {}), false);
});

test("normalizeOverrides keeps genuine disagreements with the default", () => {
  const cards = [
    { id: "done-card", doneColumn: true },
    { id: "doing-card", doneColumn: false },
  ];

  const kept = normalizeOverrides({ "done-card": false, "doing-card": true }, cards);

  assert.deepEqual(kept, { "done-card": false, "doing-card": true });
  assert.equal(isCardCollapsed("done-card", true, kept), false);
  assert.equal(isCardCollapsed("doing-card", false, kept), true);
});

test("normalizeOverrides leaves unknown ids for pruneOverrides to drop", () => {
  const cards = [{ id: "known", doneColumn: false }];

  const normalized = normalizeOverrides({ known: true, stale: true }, cards);

  // No column context for "stale", so normalization cannot judge it: it stays.
  assert.deepEqual(normalized, { known: true, stale: true });
  // Pruning is the step that removes ids the board no longer has.
  assert.deepEqual(
    pruneOverrides(
      normalized,
      cards.map((card) => card.id),
    ),
    { known: true },
  );
});

test("normalizeOverrides returns a new map and never mutates the input", () => {
  const cards = [{ id: "done-card", doneColumn: true }];
  const overrides = { "done-card": true, orphan: true };
  Object.freeze(overrides);

  const normalized = normalizeOverrides(overrides, cards);

  assert.notEqual(normalized, overrides);
  assert.deepEqual(normalized, { orphan: true });
  assert.deepEqual(overrides, { "done-card": true, orphan: true });
  // Nothing to remove still yields a fresh object.
  const untouched = normalizeOverrides({}, cards);
  assert.deepEqual(untouched, {});
});

test("expand-all then collapse-all on a Done column stores no overrides", () => {
  const done = column("Done");
  const cards = [
    { id: "card-1", doneColumn: isDoneColumn(done) },
    { id: "card-2", doneColumn: isDoneColumn(done) },
  ];
  const cardIds = cards.map((card) => card.id);

  // "Expand all" disagrees with the Done default, so it is persisted...
  const expanded = normalizeOverrides(setColumnOverrides({}, cardIds, false), cards);
  assert.deepEqual(expanded, { "card-1": false, "card-2": false });

  // ...but "Collapse all" only restates the default and stores nothing.
  const recollapsed = normalizeOverrides(setColumnOverrides(expanded, cardIds, true), cards);
  assert.deepEqual(recollapsed, {});

  // So a card moved to Doing auto-expands instead of staying pinned collapsed.
  assert.equal(isCardCollapsed("card-1", false, recollapsed), false);
});
