import type { ActivityNode, Run } from "./types";

/**
 * Sentinel scope for the Agents tab: show every node the card's shared session
 * has spawned, including unattributed ones and earlier runs.
 */
export const ALL_RUNS = "all";

/** A concrete run id, or `ALL_RUNS` for the unfiltered view. */
export type RunScope = typeof ALL_RUNS | string;

/** The run that owns a node; `null` means the backend could not attribute it. */
export function nodeRunId(node: ActivityNode): string | null {
  const runId = node.run_id;
  return runId && runId.trim() ? runId : null;
}

/** The main/root node is pinned in every scope and never counted as a child. */
export function isRootNode(node: ActivityNode): boolean {
  return node.kind === "main" || node.parent_id == null;
}

/** Attributed non-root child counts per run id. */
export function countByRun(nodes: ActivityNode[]): Record<string, number> {
  const counts: Record<string, number> = {};
  for (const node of nodes) {
    if (isRootNode(node)) continue;
    const runId = nodeRunId(node);
    if (!runId) continue;
    counts[runId] = (counts[runId] ?? 0) + 1;
  }
  return counts;
}

/**
 * Keep the root plus the selected run's children. `ALL_RUNS` returns the input
 * untouched, so unattributed nodes are only visible there.
 */
export function filterNodesForRun(nodes: ActivityNode[], scope: RunScope): ActivityNode[] {
  if (scope === ALL_RUNS) return nodes;
  return nodes.filter((node) => isRootNode(node) || nodeRunId(node) === scope);
}

/**
 * Default to the newest run, but only when it actually spawned something;
 * otherwise fall back to the unfiltered view.
 */
export function defaultRunScope(runs: Run[], nodes: ActivityNode[]): RunScope {
  const newest = runs[0];
  if (!newest?.run_id) return ALL_RUNS;
  return (countByRun(nodes)[newest.run_id] ?? 0) > 0 ? newest.run_id : ALL_RUNS;
}
