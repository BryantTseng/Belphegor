/**
 * "✓ Done" drawer action for the native /kanban board.
 *
 * The drawer header offers a one-click move to the board's Done column instead
 * of hunting for it in the List menu. The target is derived from the board's
 * columns (the same `isDoneColumn` stage probe the board uses for collapsing),
 * so a board with no Done column simply hides the button.
 *
 * The button is never confirmed and never posts a comment: a move to Done is
 * just the existing `onMove` → `POST /api/kanban/move` path. It is only blocked
 * while a turn or audit is live or a run is still queued, where an immediate
 * move would race the runner's own post-run routing.
 *
 * This module is intentionally React-free and DOM-safe to import: the
 * node:test suite loads it directly and `window` may not exist there.
 */

// `node --test` strips types without rewriting specifiers, so the runtime
// import needs its explicit extension (`allowImportingTsExtensions` in tsconfig).
import { isDoneColumn } from "./cardCollapse.ts";
import type { BoardColumn, Card } from "./types.ts";
import type { CardStatus } from "./utils.ts";

/** The Done column to move to, plus whether the card already sits there. */
export interface DoneTarget {
  column: BoardColumn;
  alreadyDone: boolean;
}

/**
 * Resolve the board's Done column for this card, or null when the board has no
 * Done column. Already-Done cards (by list or by the provider's done flag) are
 * reported so the drawer can hide the button instead of offering a no-op.
 */
export function doneTargetFor(
  columns: readonly BoardColumn[],
  card: Pick<Card, "list_id"> & { done?: boolean },
): DoneTarget | null {
  if (!card) return null;
  const column = (columns ?? []).find((item) => item && isDoneColumn(item));
  if (!column) return null;
  return {
    column,
    alreadyDone: card.list_id === column.id || card.done === true,
  };
}

/**
 * Why the Done move is unavailable right now, or null when it is allowed.
 * The message doubles as the disabled button's tooltip.
 */
export function doneDisabledReason(status: Pick<CardStatus, "kind" | "tone">): string | null {
  if (!status) return null;
  if (status.kind === "audit") return "Wait for the audit to finish";
  if (status.kind === "queued") return "Wait for the queued run to start or stop it first";
  if (status.tone === "live") return "Stop the running turn first";
  return null;
}
