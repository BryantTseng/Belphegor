// Build-identity tracking for a long-lived /kanban tab.
//
// The console is served as a prebuilt bundle, so a tab that stays open keeps
// running the JavaScript it loaded even after the bridge rebuilds and starts
// serving a new `app.js`. The first `build_id` a tab observes is therefore the
// identity of the bundle *this tab* is running: a later poll only reports a
// different id after a rebuild, which means the tab is outdated. Adopting the
// new id would hide that, so a mismatch keeps the original seen id and stays
// stale until a reload hands the tab a fresh bundle.

export interface BuildState {
  /** First non-empty build id this tab observed; `""` until one arrives. */
  seen: string;
  /** True when a newer build id appeared after this tab loaded. */
  stale: boolean;
}

/**
 * Fold one observed `build_id` into the tab's build state.
 *
 * - the first non-empty id is adopted as the loaded bundle (never stale);
 * - a missing/empty id reports no change and keeps the seen id;
 * - the same id again is current;
 * - a different non-empty id flags the tab stale but keeps the ORIGINAL id, so
 *   the mismatch survives further polls and is only cleared by a reload.
 */
export function nextBuildState(
  seen: string | null,
  incoming: string | null | undefined,
): BuildState {
  const current = seen ?? "";
  const next = typeof incoming === "string" ? incoming.trim() : "";

  if (!next) return { seen: current, stale: false };
  if (!current) return { seen: next, stale: false };
  if (current === next) return { seen: current, stale: false };
  return { seen: current, stale: true };
}
