import type { ActivityNode } from "./types";

/** A node placed by the tidy-tree layout. `x`/`y` are top-left coordinates. */
export interface PositionedNode {
  node: ActivityNode;
  x: number;
  y: number;
  width: number;
  height: number;
  depth: number;
}

export interface GraphEdge {
  id: string;
  from: PositionedNode;
  to: PositionedNode;
}

export interface GraphLayout {
  nodes: PositionedNode[];
  edges: GraphEdge[];
  width: number;
  height: number;
}

export const GRAPH_NODE_WIDTH = 168;
export const GRAPH_NODE_HEIGHT = 46;

const H_GAP = 24;
const V_GAP = 56;
const MAX_NODES = 200;

/**
 * Stable sibling/root order: earliest start first (missing timestamps last),
 * then name, then id. Plain codepoint comparison keeps it locale-independent.
 */
function compareNodes(a: ActivityNode, b: ActivityNode): number {
  const aStart = a.started_at?.trim() ?? "";
  const bStart = b.started_at?.trim() ?? "";

  if (aStart !== bStart) {
    if (!aStart) return 1;
    if (!bStart) return -1;
    return aStart < bStart ? -1 : 1;
  }

  if (a.name !== b.name) return a.name < b.name ? -1 : 1;
  if (a.id !== b.id) return a.id < b.id ? -1 : 1;
  return 0;
}

/** Duplicate ids keep their first occurrence, mirroring the API's insertion order. */
function dedupeById(nodes: ActivityNode[]): ActivityNode[] {
  const seen = new Set<string>();
  const unique: ActivityNode[] = [];
  for (const node of nodes) {
    if (seen.has(node.id)) continue;
    seen.add(node.id);
    unique.push(node);
  }
  return unique;
}

/**
 * Resolve each node to a real parent id, or `null` when the node must be a
 * root (missing/unknown/self parent, or a member of a parent cycle).
 */
function resolveParents(nodes: ActivityNode[]): Map<string, string | null> {
  const ids = new Set(nodes.map((node) => node.id));
  const parent = new Map<string, string | null>();

  for (const node of nodes) {
    const raw = node.parent_id ?? null;
    parent.set(node.id, raw && raw !== node.id && ids.has(raw) ? raw : null);
  }

  const resolved = new Map(parent);
  const done = new Set<string>();

  for (const node of nodes) {
    if (done.has(node.id)) continue;

    const path: string[] = [];
    const indexInPath = new Map<string, number>();
    let current: string | null = node.id;

    while (current !== null && !done.has(current)) {
      const loopAt = indexInPath.get(current);
      if (loopAt !== undefined) {
        // Every node on the loop becomes a root so the remaining ancestry
        // (nodes before `loopAt`) can hang off a now-acyclic tree.
        for (let i = loopAt; i < path.length; i += 1) {
          resolved.set(path[i], null);
        }
        break;
      }
      indexInPath.set(current, path.length);
      path.push(current);
      current = parent.get(current) ?? null;
    }

    for (const id of path) done.add(id);
  }

  return resolved;
}

/** Keep roots when the graph exceeds the render cap, then fill from input order. */
function limitNodes(
  nodes: ActivityNode[],
  parents: Map<string, string | null>,
): ActivityNode[] {
  if (nodes.length <= MAX_NODES) return nodes;

  const roots: ActivityNode[] = [];
  const others: ActivityNode[] = [];
  for (const node of nodes) {
    if ((parents.get(node.id) ?? null) === null) roots.push(node);
    else others.push(node);
  }

  const kept: ActivityNode[] = [];
  for (const node of roots) {
    if (kept.length >= MAX_NODES) break;
    kept.push(node);
  }
  for (const node of others) {
    if (kept.length >= MAX_NODES) break;
    kept.push(node);
  }
  return kept;
}

function buildTree(
  nodes: ActivityNode[],
  parents: Map<string, string | null>,
): { byParent: Map<string, ActivityNode[]>; roots: ActivityNode[] } {
  const byParent = new Map<string, ActivityNode[]>();
  const roots: ActivityNode[] = [];

  for (const node of nodes) {
    const parentId = parents.get(node.id) ?? null;
    if (parentId === null) {
      roots.push(node);
      continue;
    }
    const children = byParent.get(parentId);
    if (children) children.push(node);
    else byParent.set(parentId, [node]);
  }

  for (const children of byParent.values()) children.sort(compareNodes);
  roots.sort(compareNodes);

  return { byParent, roots };
}

/**
 * Deterministic top-down tidy tree. Pure: no clock, no DOM, no randomness, so
 * the same `ActivityNode[]` topology always produces the same geometry.
 */
export function buildGraphLayout(nodes: ActivityNode[]): GraphLayout {
  const unique = dedupeById(nodes);
  if (unique.length === 0) {
    return { nodes: [], edges: [], width: 0, height: 0 };
  }

  const initialParents = resolveParents(unique);
  const selected = limitNodes(unique, initialParents);
  const parents = resolveParents(selected);
  const { byParent, roots } = buildTree(selected, parents);

  const widths = new Map<string, number>();

  const measure = (node: ActivityNode): number => {
    const cached = widths.get(node.id);
    if (cached !== undefined) return cached;

    const children = byParent.get(node.id) ?? [];
    let width = GRAPH_NODE_WIDTH;

    if (children.length > 0) {
      let childrenWidth = H_GAP * (children.length - 1);
      for (const child of children) childrenWidth += measure(child);
      width = Math.max(width, childrenWidth);
    }

    widths.set(node.id, width);
    return width;
  };

  const positioned: PositionedNode[] = [];
  const edges: GraphEdge[] = [];
  let maxDepth = 0;

  const place = (
    node: ActivityNode,
    left: number,
    depth: number,
    parent: PositionedNode | null,
  ): void => {
    const subtreeWidth = widths.get(node.id) ?? GRAPH_NODE_WIDTH;
    const x = left + (subtreeWidth - GRAPH_NODE_WIDTH) / 2;
    const y = depth * (GRAPH_NODE_HEIGHT + V_GAP);

    const current: PositionedNode = {
      node,
      x,
      y,
      width: GRAPH_NODE_WIDTH,
      height: GRAPH_NODE_HEIGHT,
      depth,
    };

    if (depth > maxDepth) maxDepth = depth;
    positioned.push(current);
    if (parent) {
      edges.push({
        id: `${parent.node.id}->${node.id}`,
        from: parent,
        to: current,
      });
    }

    const children = byParent.get(node.id) ?? [];
    if (children.length === 0) return;

    let childrenWidth = H_GAP * (children.length - 1);
    for (const child of children) {
      childrenWidth += widths.get(child.id) ?? GRAPH_NODE_WIDTH;
    }

    let cursor = left + (subtreeWidth - childrenWidth) / 2;
    for (const child of children) {
      place(child, cursor, depth + 1, current);
      cursor += (widths.get(child.id) ?? GRAPH_NODE_WIDTH) + H_GAP;
    }
  };

  let cursor = 0;
  for (const root of roots) {
    const rootWidth = measure(root);
    place(root, cursor, 0, null);
    cursor += rootWidth + H_GAP;
  }

  const width =
    roots.length === 0
      ? 0
      : roots.reduce(
          (total, root) => total + (widths.get(root.id) ?? GRAPH_NODE_WIDTH),
          0,
        ) +
        H_GAP * (roots.length - 1);
  const height = maxDepth * (GRAPH_NODE_HEIGHT + V_GAP) + GRAPH_NODE_HEIGHT;

  return { nodes: positioned, edges, width, height };
}

/**
 * Cheap memoization key for `useMemo`. Deliberately ignores state, model,
 * tokens, cost and timestamps so a polling refresh with identical topology
 * does not relayout the graph. Duplicate ids are collapsed first-wins, matching
 * `buildGraphLayout`.
 */
export function graphTopologySignature(nodes: ActivityNode[]): string {
  const seen = new Set<string>();
  const pairs: string[] = [];

  for (const node of nodes) {
    if (seen.has(node.id)) continue;
    seen.add(node.id);
    pairs.push(`${node.id}:${node.parent_id ?? ""}`);
  }

  pairs.sort();
  return pairs.join("|");
}
