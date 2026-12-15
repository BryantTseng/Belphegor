import { useMemo } from "react";
import type { ActivityNode, Run } from "./types";
import { EmptyState } from "./components/Shared";
import { ALL_RUNS } from "./runScope";
import type { RunScope } from "./runScope";
import { buildRunBadges, nodeRoleLabel, runBadgeAria, runBadgeForNode } from "./runLabel";
import {
  elapsedMs,
  fmtCost,
  fmtElapsed,
  fmtTokens,
  isNodeError,
  isNodeLive,
  isNodeSuccess,
  totalTokens,
} from "./utils";

interface TreeItem {
  node: ActivityNode;
  depth: number;
}

function buildTree(nodes: ActivityNode[]): TreeItem[] {
  const byParent = new Map<string, ActivityNode[]>();
  const ids = new Set(nodes.map((node) => node.id));
  const roots: ActivityNode[] = [];

  for (const node of nodes) {
    const parent = node.parent_id && ids.has(node.parent_id) ? node.parent_id : null;
    if (!parent) {
      roots.push(node);
      continue;
    }
    const list = byParent.get(parent) ?? [];
    list.push(node);
    byParent.set(parent, list);
  }

  const sortByStart = (a: ActivityNode, b: ActivityNode) =>
    (a.started_at ?? "").localeCompare(b.started_at ?? "");
  const items: TreeItem[] = [];
  const visit = (node: ActivityNode, depth: number) => {
    items.push({ node, depth });
    for (const child of (byParent.get(node.id) ?? []).sort(sortByStart)) visit(child, depth + 1);
  };
  for (const root of roots.sort(sortByStart)) visit(root, 0);
  return items;
}

export function ActivityTree({
  nodes,
  selectedId,
  onSelect,
  now,
  previewId = null,
  onHover,
  runs,
  scope,
}: {
  nodes: ActivityNode[];
  selectedId: string | null;
  onSelect: (nodeId: string) => void;
  now: number;
  previewId?: string | null;
  onHover?: (
    nodeId: string | null,
    anchor?: DOMRect | null,
    point?: { x: number; y: number } | null,
  ) => void;
  /** Card runs, used to attribute subagent nodes to a run in the all-runs view. */
  runs?: Run[];
  /** Current run scope; run chips only render when this is `ALL_RUNS`. */
  scope?: RunScope;
}) {
  const items = useMemo(() => buildTree(nodes), [nodes]);
  const showRuns = scope === ALL_RUNS;
  const badges = useMemo(() => buildRunBadges(runs ?? [], nodes), [runs, nodes]);

  if (nodes.length === 0) {
    return <EmptyState>No subagent activity for this card yet.</EmptyState>;
  }

  return (
    <ul className="kb-tree" aria-label="Subagent tree">
      {items.map(({ node, depth }) => {
        const live = isNodeLive(node);
        const tone = live ? "live" : isNodeError(node) ? "error" : isNodeSuccess(node) ? "ok" : "idle";
        const tokens = totalTokens(node);
        const badge = showRuns ? runBadgeForNode(badges, node) : null;
        const skills = (node.skills_used ?? []).map((skill) => skill.trim()).filter(Boolean);
        return (
          <li key={node.id}>
            <button
              type="button"
              className={`kb-tree-node${selectedId === node.id ? " kb-tree-node-active" : ""}${
                previewId === node.id ? " kb-tree-node-preview" : ""
              }`}
              style={{ paddingLeft: `${8 + depth * 16}px` }}
              title={badge?.title}
              onMouseEnter={(event) => onHover?.(node.id, event.currentTarget.getBoundingClientRect())}
              onMouseLeave={(event) =>
                onHover?.(null, undefined, { x: event.clientX, y: event.clientY })
              }
              onClick={() => onSelect(node.id)}
              aria-pressed={selectedId === node.id}
            >
              {badge ? (
                <span className="kb-sr-only">{runBadgeAria(badge)}</span>
              ) : null}
              <span className={`kb-dot kb-dot-${tone}`} aria-hidden="true" />
              <span className="kb-tree-main">
                <span className="kb-tree-name">{node.name}</span>
                <span className="kb-tree-meta">
                  {badge ? (
                    <span
                      className="kb-run-chip"
                      style={{ color: badge.color, borderColor: badge.color }}
                      title={badge.title}
                    >
                      {badge.short}
                    </span>
                  ) : null}
                  <span className="kb-tree-kind">{nodeRoleLabel(node)}</span>
                  {node.model ? <span className="kb-mono">{node.model}</span> : null}
                  <span>{fmtElapsed(elapsedMs(node.started_at, node.ended_at, now))}</span>
                  <span>{fmtTokens(tokens)} tok</span>
                  <span>{fmtCost(node.cost_usd)}</span>
                </span>
                {skills.length > 0 ? (
                  <span
                    className="kb-skill-chips"
                    role="list"
                    aria-label={`Skills: ${skills.join(", ")}`}
                    title={`Skills: ${skills.join(", ")}`}
                  >
                    {skills.map((skill, index) => (
                      <span key={`${skill}:${index}`} className="kb-skill-chip" role="listitem">
                        {skill}
                      </span>
                    ))}
                  </span>
                ) : null}
              </span>
            </button>
          </li>
        );
      })}
    </ul>
  );
}
