/**
 * Pure "a card entered a needs-action column" transition helpers for the
 * native board.
 *
 * The board chimes at most once per render pass that moves at least one card
 * into a needs-action column (`Need Action`, `Needs Action`, `Flagged`,
 * `Blocked`). These helpers only compute the diff; the caller owns the
 * baseline and the audio, so this module stays React- and DOM-free and the
 * `node:test` suite can import it directly.
 *
 * The column test mirrors `utils.isNeedsActionColumn` because `node --test`
 * cannot resolve that module's extensionless imports (the same reason
 * `runScope.ts` mirrors the liveness regex). `needActionAlert.test.ts` asserts
 * the two stay in lockstep.
 */

const NEEDS_ACTION_RE = /need[s]?\s*action|flagged|blocked/i;

/** Mirrors `utils.isNeedsActionColumn`: the column name is the source of truth. */
function isNeedsActionColumnName(name: string | null | undefined): boolean {
  return NEEDS_ACTION_RE.test(name ?? "");
}

export interface NeedActionTransition {
  /** Card ids that moved into a needs-action column, in input order. */
  entered: string[];
  /** Card ids that left every needs-action column, in baseline order. */
  left: string[];
  /** New baseline: every card currently in a needs-action column. */
  next: Set<string>;
}

export interface NeedsActionBoard {
  id: string;
  cards: ReadonlyArray<{ id: string; list_name?: string | null }>;
}

export interface NeedsActionBoardsDiff {
  /** Boards with arrivals this pass, in board order; `cardIds` in card order. */
  entered: Array<{ boardId: string; cardIds: string[] }>;
  /** New per-board baselines, including carried-over ones for absent boards. */
  next: Map<string, Set<string>>;
}

/**
 * Diff one board's needs-action membership against `previous`.
 *
 * A null/undefined baseline is a cold start: the first snapshot is recorded
 * silently so opening the board never rings. The baseline is never mutated.
 */
export function diffNeedsAction(
  previous: ReadonlySet<string> | null | undefined,
  cards: ReadonlyArray<{ id: string; list_name?: string | null }>,
): NeedActionTransition {
  const next = new Set<string>();
  for (const card of cards) {
    if (isNeedsActionColumnName(card.list_name)) next.add(card.id);
  }

  if (!previous) return { entered: [], left: [], next };

  const entered = Array.from(next).filter((id) => !previous.has(id));
  const left = Array.from(previous).filter((id) => !next.has(id));
  return { entered, left, next };
}

/**
 * Diff every board of the current pass.
 *
 * Only boards with a known baseline can ring, so a board seen for the first
 * time is recorded silently. Baselines for boards missing from `boards` are
 * copied forward unchanged, so a board does not ring on its next appearance.
 */
export function diffNeedsActionBoards(
  previous: ReadonlyMap<string, ReadonlySet<string>>,
  boards: ReadonlyArray<NeedsActionBoard>,
): NeedsActionBoardsDiff {
  const entered: Array<{ boardId: string; cardIds: string[] }> = [];
  const next = new Map<string, Set<string>>();

  for (const board of boards) {
    const diff = diffNeedsAction(previous.get(board.id), board.cards);
    next.set(board.id, diff.next);
    if (diff.entered.length > 0) {
      entered.push({ boardId: board.id, cardIds: diff.entered });
    }
  }

  // Boards absent from this pass keep their baseline (as a fresh copy).
  for (const [boardId, ids] of previous) {
    if (next.has(boardId)) continue;
    next.set(boardId, new Set(ids));
  }

  return { entered, next };
}
