/**
 * Pure "unseen in a needs-action column" state for the native /kanban board.
 *
 * Cards sitting in a needs-action column blink their border until the user
 * opens that card once. Seen ids are namespaced per board
 * (`kb.kanban.needsSeen.<boardId>`) and reconciled against the current
 * needs-action membership: leaving every needs-action column (or deleting the
 * card) clears the entry, so a later return blinks again.
 *
 * This module is intentionally React-free and DOM-safe to import: the
 * node:test suite loads it directly and `window` may not exist there.
 */

/** localStorage key prefix; the board id is appended by `needsSeenPrefKey`. */
export const NEEDS_SEEN_PREF_PREFIX = "kb.kanban.needsSeen.";

// Mirrors `utils.isNeedsActionColumn`; node --test cannot resolve that module's
// extensionless imports. `needActionSeen.test.ts` asserts the two stay in lockstep.
const NEEDS_ACTION_RE = /need[s]?\s*action|flagged|blocked/i;

/** localStorage key for a board's seen card ids. */
export function needsSeenPrefKey(boardId: string): string {
  return `${NEEDS_SEEN_PREF_PREFIX}${boardId}`;
}

/** Mirrors `utils.isNeedsActionColumn`: the column name is the source of truth. */
export function isNeedsActionColumnName(name: string | null | undefined): boolean {
  return NEEDS_ACTION_RE.test(name ?? "");
}

/** True when a card in `columnName` has not been opened since arriving there. */
export function isUnseenNeedsAction(
  cardId: string,
  columnName: string | null | undefined,
  seen: ReadonlySet<string>,
): boolean {
  return isNeedsActionColumnName(columnName) && !seen.has(cardId);
}

/** Mark one card seen. Returns a NEW set without mutating the input. */
export function markSeen(seen: ReadonlySet<string>, cardId: string): Set<string> {
  const next = new Set(seen);
  next.add(cardId);
  return next;
}

/**
 * Keep only seen ids whose card is currently in a needs-action column. Cards
 * that left, were deleted or no longer exist drop out and re-arm on re-entry.
 */
export function reconcileSeen(
  seen: ReadonlySet<string>,
  cards: ReadonlyArray<{ id: string; list_name?: string | null }>,
): Set<string> {
  const needsAction = new Set<string>();
  for (const card of cards) {
    if (isNeedsActionColumnName(card.list_name)) needsAction.add(card.id);
  }
  const next = new Set<string>();
  for (const cardId of seen) {
    if (needsAction.has(cardId)) next.add(cardId);
  }
  return next;
}

/** Parse persisted JSON defensively: null/garbage/non-array/odd entries -> ignored. */
export function parseSeen(raw: string | null): Set<string> {
  if (!raw) return new Set();

  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return new Set();
  }

  if (!Array.isArray(parsed)) return new Set();

  const seen = new Set<string>();
  for (const value of parsed) {
    if (typeof value === "string" && value.length > 0) seen.add(value);
  }
  return seen;
}

/** Guarded localStorage read; empty set when window/storage is unavailable or JSON is bad. */
export function readSeen(boardId: string): Set<string> {
  if (typeof window === "undefined") return new Set();
  try {
    // Accessing localStorage can itself throw (disabled storage / private mode).
    return parseSeen(window.localStorage.getItem(needsSeenPrefKey(boardId)));
  } catch {
    return new Set();
  }
}

/** Guarded localStorage write; silently ignores storage failures. */
export function writeSeen(boardId: string, seen: ReadonlySet<string>): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(needsSeenPrefKey(boardId), JSON.stringify([...seen]));
  } catch {
    // ignore storage failures (private mode, quota, disabled storage)
  }
}
