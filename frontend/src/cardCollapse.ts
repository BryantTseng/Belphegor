/**
 * Pure card-collapse state for the native /kanban board.
 *
 * Done-stage cards start collapsed (they are mostly archaeology); every other
 * card starts expanded. The user can flip any single card, and a column header
 * can collapse/expand every card it holds. Only *overrides* are persisted, so a
 * card keeps the column default unless the user explicitly disagreed with it:
 *
 *   collapsed = overrides[cardId] ?? isDoneColumn(column)
 *
 * State is namespaced per board (`kb.kanban.collapsed.<boardId>`) so switching
 * boards never leaks one board's overrides into another.
 *
 * This module is intentionally React-free and DOM-safe to import: the
 * node:test suite loads it directly and `window` may not exist there.
 */

// `node --test` strips types without rewriting specifiers, so the runtime
// import needs its explicit extension (`allowImportingTsExtensions` in tsconfig).
import { stageKey } from "./stageTone.ts";
import type { BoardColumn } from "./types";

/** Per-card collapse overrides: `true` = collapsed, `false` = expanded. */
export type CollapseOverrides = Record<string, boolean>;

/** localStorage key prefix; the board id is appended by `collapsePrefKey`. */
export const COLLAPSE_PREF_PREFIX = "kb.kanban.collapsed.";

/** localStorage key for a board's card-collapse overrides. */
export function collapsePrefKey(boardId: string): string {
  return `${COLLAPSE_PREF_PREFIX}${boardId}`;
}

/** True when the column is the Done stage (delegates to stageKey). */
export function isDoneColumn(column: Pick<BoardColumn, "name" | "type">): boolean {
  return stageKey(column?.name ?? "", column?.type) === "done";
}

/** Explicit override wins; otherwise Done columns default to collapsed. */
export function isCardCollapsed(
  cardId: string,
  doneColumn: boolean,
  overrides: CollapseOverrides,
): boolean {
  const override = overrides ? overrides[cardId] : undefined;
  return typeof override === "boolean" ? override : doneColumn;
}

/**
 * Flip one card. Returns a NEW map. If the new value equals the column
 * default, delete the entry instead of storing a redundant override.
 */
export function toggleCardOverride(
  overrides: CollapseOverrides,
  cardId: string,
  doneColumn: boolean,
): CollapseOverrides {
  const next = { ...(overrides ?? {}) };
  const collapsed = !isCardCollapsed(cardId, doneColumn, next);
  if (collapsed === doneColumn) {
    delete next[cardId];
  } else {
    next[cardId] = collapsed;
  }
  return next;
}

/** Set an explicit collapsed value for every listed card. Returns a NEW map. */
export function setColumnOverrides(
  overrides: CollapseOverrides,
  cardIds: ReadonlyArray<string>,
  collapsed: boolean,
): CollapseOverrides {
  const next = { ...(overrides ?? {}) };
  for (const cardId of cardIds) next[cardId] = collapsed;
  return next;
}

/** Drop entries that merely restate each card's column default. Returns a NEW map. */
export function normalizeOverrides(
  overrides: CollapseOverrides,
  cards: ReadonlyArray<{ id: string; doneColumn: boolean }>,
): CollapseOverrides {
  const next = { ...(overrides ?? {}) };
  for (const card of cards) {
    if (next[card.id] === card.doneColumn) delete next[card.id];
  }
  return next;
}

/** Drop entries for ids not in cardIds. Returns a NEW map. */
export function pruneOverrides(
  overrides: CollapseOverrides,
  cardIds: ReadonlyArray<string>,
): CollapseOverrides {
  const keep = new Set(cardIds);
  const next: CollapseOverrides = {};
  for (const [cardId, value] of Object.entries(overrides ?? {})) {
    if (keep.has(cardId)) next[cardId] = value;
  }
  return next;
}

/** Parse persisted JSON defensively: null/garbage/array/non-boolean values -> ignored. */
export function parseOverrides(raw: string | null): CollapseOverrides {
  if (!raw) return {};

  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return {};
  }

  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return {};

  const overrides: CollapseOverrides = {};
  for (const [cardId, value] of Object.entries(parsed as Record<string, unknown>)) {
    if (typeof value === "boolean") overrides[cardId] = value;
  }
  return overrides;
}

/** Guarded localStorage read; returns {} when window/storage is unavailable or JSON is bad. */
export function readOverrides(boardId: string): CollapseOverrides {
  if (typeof window === "undefined") return {};
  try {
    // Accessing localStorage can itself throw (disabled storage / private mode).
    const raw = window.localStorage.getItem(collapsePrefKey(boardId));
    return parseOverrides(raw);
  } catch {
    return {};
  }
}

/** Guarded localStorage write; silently ignores storage failures. */
export function writeOverrides(boardId: string, overrides: CollapseOverrides): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(collapsePrefKey(boardId), JSON.stringify(overrides));
  } catch {
    // ignore storage failures (private mode, quota, disabled storage)
  }
}
