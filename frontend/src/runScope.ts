import type { ActivityNode, Run } from "./types";

// Mirrors `utils.isNodeLive` (which `node --test` cannot import extensionless).
const ACTIVE_STATE_RE = /run|start|active|work|progress|queue|pending/i;
const DONE_STATE_RE = /done|complete|finish|success|fail|error|cancel|stop/i;

function isLiveNode(node: ActivityNode): boolean {
  if (node.ended_at) return false;
  const state = node.state ?? "";
  if (!state) return false;
  return ACTIVE_STATE_RE.test(state) && !DONE_STATE_RE.test(state);
}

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
 * Keep the run's session root, the selected run's children, and every ancestor of a kept
 * node. Walking the parent chain matters because a run can spawn a subagent
 * under a parent from an earlier run; scoping to the child's run must not
 * orphan it. `ALL_RUNS` returns the input untouched, so unattributed nodes are
 * only visible there.
 */
export function filterNodesForRun(
  nodes: ActivityNode[],
  scope: RunScope,
  runs: Run[] = [],
): ActivityNode[] {
  if (scope === ALL_RUNS) return nodes;
  const byId = new Map(nodes.map((node) => [node.id, node]));
  // A card that rotated sessions has one root per session. When the scoped
  // run's session root is present, pin only that one; other sessions' roots
  // belong to other runs. Without a match (legacy runs), pin every root.
  const session = runs.find((run) => run.run_id === scope)?.session_id?.trim() || null;
  const pinOnly = session && byId.has(session) ? session : null;
  const keep = new Set<string>();
  for (const node of nodes) {
    if (isRootNode(node)) {
      if (pinOnly && node.id !== pinOnly) continue;
    } else if (nodeRunId(node) !== scope) {
      continue;
    }
    keep.add(node.id);
    let parentId = node.parent_id ?? null;
    while (parentId && byId.has(parentId) && !keep.has(parentId)) {
      const parent = byId.get(parentId) as ActivityNode;
      keep.add(parent.id);
      parentId = parent.parent_id ?? null;
    }
  }
  return nodes.filter((node) => keep.has(node.id));
}

/**
 * Resolve the scope to display. A valid user choice (including `ALL_RUNS`) is
 * sticky across polls; an absent or stale choice falls back to the computed
 * default. Keep the caller's stored choice untouched so it can survive a
 * transient poll that temporarily omits the run.
 */
export function resolveRunScope(
  choice: RunScope | null,
  runs: Run[],
  nodes: ActivityNode[],
): RunScope {
  if (choice === ALL_RUNS) return ALL_RUNS;
  if (choice && runs.some((run) => run.run_id === choice)) return choice;
  return defaultRunScope(runs, nodes);
}

/**
 * Pick the node to show for the current scope. Keep the current selection when
 * it is still visible; otherwise prefer a live node when nothing is selected,
 * then the pinned root, then the first node. An empty list selects nothing.
 */
export function pickVisibleSelection(
  nodes: ActivityNode[],
  currentId: string | null,
): string | null {
  if (nodes.length === 0) return null;
  if (currentId && nodes.some((node) => node.id === currentId)) return currentId;
  if (!currentId) {
    const live = [...nodes].reverse().find(isLiveNode);
    if (live) return live.id;
  }
  return (nodes.find(isRootNode) ?? nodes[0]).id;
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
