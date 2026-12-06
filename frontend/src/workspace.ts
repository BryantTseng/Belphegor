// Pure helpers for rendering a card's workspace git state. Kept dependency-free
// so they can be unit-tested with `node --test` and reused by the drawer.

import type { Workspace } from "./types";

/** Fields the dirty label needs. */
export type DirtyLabelSource = Pick<Workspace, "dirty" | "dirty_count">;

/** Fields the dirty tooltip needs. */
export type DirtyTooltipSource = Pick<Workspace, "dirty" | "dirty_files">;

/**
 * Compact drawer label for the workspace state:
 * - unknown (`dirty` null/absent) → "—"
 * - clean → "no"
 * - dirty → "N file(s)", defaulting to 1 file when the count is missing or bad.
 */
export function dirtyLabel(
  workspace: DirtyLabelSource | null | undefined,
): string {
  if (!workspace || workspace.dirty == null) return "—";
  if (!workspace.dirty) return "no";
  const raw = workspace.dirty_count;
  const count =
    typeof raw === "number" && Number.isFinite(raw) && raw > 0
      ? Math.floor(raw)
      : 1;
  return `${count} file${count === 1 ? "" : "s"}`;
}

/**
 * Hover text for the dirty property: the sampled paths one per line, or a plain
 * sentence when there is nothing to list. Unknown state gets no tooltip.
 */
export function dirtyTooltip(
  workspace: DirtyTooltipSource | null | undefined,
): string | undefined {
  if (!workspace || workspace.dirty == null) return undefined;
  if (!workspace.dirty) return "No uncommitted changes";
  const files = (workspace.dirty_files ?? []).filter(
    (path): path is string => typeof path === "string" && path.trim() !== "",
  );
  return files.length > 0 ? files.join("\n") : "Uncommitted changes";
}

/** Fields the dirty summary line needs. */
export type DirtySummarySource = Pick<Workspace, "dirty_summary">;

/**
 * Muted summary line for the Details tab ("3 modified · 1 untracked").
 * Zero/unknown counts are omitted; no counts at all yields "".
 */
export function dirtySummaryText(
  workspace: DirtySummarySource | null | undefined,
): string {
  const summary = workspace?.dirty_summary;
  if (!summary) return "";
  const parts: string[] = [];
  const add = (value: number | null | undefined, word: string): void => {
    if (typeof value === "number" && Number.isFinite(value) && value > 0) {
      parts.push(`${value} ${word}`);
    }
  };
  add(summary.modified, "modified");
  add(summary.added, "added");
  add(summary.deleted, "deleted");
  add(summary.untracked, "untracked");
  return parts.join(" · ");
}

/** How many changed paths are not shown in the sampled list (0 when none). */
export function dirtyHiddenCount(
  workspace: Pick<Workspace, "dirty_count" | "dirty_files"> | null | undefined,
): number {
  if (!workspace) return 0;
  const total = workspace.dirty_count;
  if (typeof total !== "number" || !Number.isFinite(total)) return 0;
  const shown = (workspace.dirty_files ?? []).length;
  const hidden = Math.floor(total) - shown;
  return hidden > 0 ? hidden : 0;
}
