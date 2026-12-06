/**
 * Pipeline stage identity for the native /kanban board.
 *
 * Columns are named by the operator (and the Planka backend only knows
 * `open`/`closed`), so the visual stage is derived from the column name.
 * This module is intentionally React-free: `stageTone.ts` feeds the
 * `data-stage` attributes that `styles/board-theme.css` colors.
 */

export type StageKey =
  | "backlog"
  | "todo"
  | "queue"
  | "planning"
  | "needs"
  | "doing"
  | "done";

/** Human labels for the stage identity (kept short; used for a11y/tooltips). */
export const STAGE_LABELS: Record<StageKey, string> = {
  backlog: "Backlog",
  todo: "To-do",
  queue: "Queue",
  planning: "Planning",
  needs: "Need action",
  doing: "Doing",
  done: "Done",
};

/**
 * Normalized column-name aliases. Keys are already lowercased, trimmed and
 * whitespace-collapsed; see `normalizeStageName`.
 *
 * `Auditing` and `Flagged` are retired columns: audits are requested from the
 * card drawer, and audit results (labels + comment) land in `Need Action`, so
 * those names fall through to the neutral `backlog` stage.
 */
const STAGE_BY_NAME: Record<string, StageKey> = {
  backlog: "backlog",
  "to-do": "todo",
  todo: "todo",
  "to do": "todo",
  queue: "queue",
  planning: "planning",
  "need action": "needs",
  "needs action": "needs",
  needs: "needs",
  doing: "doing",
  "in progress": "doing",
  done: "done",
  closed: "done",
  complete: "done",
  completed: "done",
};

/** Lowercase, trim, and collapse runs of whitespace (including tabs/newlines). */
export function normalizeStageName(name: string): string {
  return (name ?? "").trim().toLowerCase().replace(/\s+/g, " ");
}

/**
 * Resolve a column to its pipeline stage.
 *
 * Closed columns are always Done regardless of their display name; unknown
 * names fall back to Backlog so a custom column still renders neutrally.
 */
export function stageKey(name: string, type?: string | null): StageKey {
  if (type === "closed") return "done";
  return STAGE_BY_NAME[normalizeStageName(name)] ?? "backlog";
}
