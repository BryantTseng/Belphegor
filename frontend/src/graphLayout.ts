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

export interface GraphPoint {
  x: number;
  y: number;
}

export interface GraphEdge {
  id: string;
  from: PositionedNode;
  to: PositionedNode;
  /** Orthogonal polyline from parent bottom to child top. */
  points: GraphPoint[];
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
const ROW_GAP = 36;
const MAX_COLUMNS = 4;
const MAX_ROW_WIDTH =
  MAX_COLUMNS * GRAPH_NODE_WIDTH + (MAX_COLUMNS - 1) * H_GAP;
/** Margin for the left-side routing trunk of each parent's children block. */
const X_PAD = H_GAP / 2;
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

interface SubtreeMetrics {
  width: number;
  height: number;
}

interface PackedItem extends SubtreeMetrics {
  id: string;
}

interface PackedRow {
  items: PackedItem[];
  width: number;
  height: number;
}

/** Greedy left-to-right row packing bounded by `MAX_ROW_WIDTH`. */
function packRows(items: PackedItem[]): PackedRow[] {
  const rows: PackedRow[] = [];
  let current: PackedRow | null = null;

  for (const item of items) {
    if (current && current.width + H_GAP + item.width > MAX_ROW_WIDTH) {
      rows.push(current);
      current = null;
    }
    if (!current) {
      current = { items: [item], width: item.width, height: item.height };
    } else {
      current.items.push(item);
      current.width += H_GAP + item.width;
      current.height = Math.max(current.height, item.height);
    }
  }
  if (current) rows.push(current);
  return rows;
}

/** Drop duplicate and collinear vertices so paths stay minimal and orthogonal. */
function simplifyPoints(raw: GraphPoint[]): GraphPoint[] {
  const points: GraphPoint[] = [];
  for (const point of raw) {
    const last = points[points.length - 1];
    if (last && last.x === point.x && last.y === point.y) continue;
    if (points.length >= 2) {
      const prev = points[points.length - 2];
      const collinearX = prev.x === last.x && last.x === point.x;
      const collinearY = prev.y === last.y && last.y === point.y;
      if (collinearX || collinearY) {
        points[points.length - 1] = point;
        continue;
      }
    }
    points.push(point);
  }
  return points;
}

/**
 * Deterministic top-down tidy tree that wraps wide sibling groups into a
 * bounded multi-row grid. Pure: no clock, no DOM, no randomness, so the same
 * `ActivityNode[]` topology always produces the same geometry.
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

  const metrics = new Map<string, SubtreeMetrics>();

  const measure = (node: ActivityNode): SubtreeMetrics => {
    const cached = metrics.get(node.id);
    if (cached !== undefined) return cached;

    const children = byParent.get(node.id) ?? [];
    let width = GRAPH_NODE_WIDTH;
    let height = GRAPH_NODE_HEIGHT;

    if (children.length > 0) {
      const rows = packRows(
        children.map((child) => {
          const childMetrics = measure(child);
          return { id: child.id, ...childMetrics };
        }),
      );
      const blockWidth = rows.reduce((max, row) => Math.max(max, row.width), 0);
      const blockHeight =
        rows.reduce((total, row) => total + row.height, 0) +
        ROW_GAP * (rows.length - 1);
      width = Math.max(GRAPH_NODE_WIDTH, blockWidth);
      height = GRAPH_NODE_HEIGHT + V_GAP + blockHeight;
    }

    const result = { width, height };
    metrics.set(node.id, result);
    return result;
  };

  const positioned: PositionedNode[] = [];
  const edges: GraphEdge[] = [];

  const place = (
    node: ActivityNode,
    left: number,
    top: number,
    depth: number,
  ): PositionedNode => {
    const subtreeWidth = measure(node).width;
    const x = left + (subtreeWidth - GRAPH_NODE_WIDTH) / 2;

    const current: PositionedNode = {
      node,
      x,
      y: top,
      width: GRAPH_NODE_WIDTH,
      height: GRAPH_NODE_HEIGHT,
      depth,
    };

    positioned.push(current);

    const children = byParent.get(node.id) ?? [];
    if (children.length === 0) return current;

    const childById = new Map(children.map((child) => [child.id, child]));
    const rows = packRows(
      children.map((child) => {
        const childMetrics = measure(child);
        return { id: child.id, ...childMetrics };
      }),
    );

    const parentBottom = top + GRAPH_NODE_HEIGHT;
    const parentCenterX = x + GRAPH_NODE_WIDTH / 2;
    const rail0Y = parentBottom + V_GAP / 2;
    // Left margin of this subtree is clear of its cards and of the gap to the
    // previous sibling cell, so the trunk never crosses a node rect.
    const trunkX = left - H_GAP / 2;

    let rowTop = parentBottom + V_GAP;
    for (let rowIndex = 0; rowIndex < rows.length; rowIndex += 1) {
      const row = rows[rowIndex];
      const railY = rowIndex === 0 ? rail0Y : rowTop - ROW_GAP / 2;
      let childLeft = left;

      for (const item of row.items) {
        const child = childById.get(item.id);
        if (!child) continue;
        const childPos = place(child, childLeft, rowTop, depth + 1);
        const childCenterX = childPos.x + childPos.width / 2;
        const rawPoints: GraphPoint[] =
          rowIndex === 0
            ? [
                { x: parentCenterX, y: parentBottom },
                { x: parentCenterX, y: rail0Y },
                { x: childCenterX, y: rail0Y },
                { x: childCenterX, y: childPos.y },
              ]
            : [
                { x: parentCenterX, y: parentBottom },
                { x: parentCenterX, y: rail0Y },
                { x: trunkX, y: rail0Y },
                { x: trunkX, y: railY },
                { x: childCenterX, y: railY },
                { x: childCenterX, y: childPos.y },
              ];
        edges.push({
          id: `${current.node.id}->${child.id}`,
          from: current,
          to: childPos,
          points: simplifyPoints(rawPoints),
        });
        childLeft += item.width + H_GAP;
      }

      rowTop += row.height + ROW_GAP;
    }

    return current;
  };

  const rootById = new Map(roots.map((root) => [root.id, root]));
  const rootRows = packRows(
    roots.map((root) => {
      const rootMetrics = measure(root);
      return { id: root.id, ...rootMetrics };
    }),
  );

  let rootTop = 0;
  for (const row of rootRows) {
    let rootLeft = X_PAD;
    for (const item of row.items) {
      const root = rootById.get(item.id);
      if (!root) continue;
      place(root, rootLeft, rootTop, 0);
      rootLeft += item.width + H_GAP;
    }
    rootTop += row.height + ROW_GAP;
  }

  const contentWidth = rootRows.reduce(
    (max, row) => Math.max(max, row.width),
    0,
  );
  const height =
    rootRows.reduce((total, row) => total + row.height, 0) +
    ROW_GAP * (rootRows.length - 1);
  const width = contentWidth === 0 ? 0 : contentWidth + X_PAD * 2;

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
