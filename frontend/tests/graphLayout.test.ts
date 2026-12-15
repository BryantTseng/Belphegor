import test from "node:test";
import assert from "node:assert/strict";

import type { ActivityNode } from "../src/types.ts";
import {
  buildGraphLayout,
  GRAPH_NODE_HEIGHT,
  GRAPH_NODE_WIDTH,
} from "../src/graphLayout.ts";
import type { GraphLayout, GraphPoint } from "../src/graphLayout.ts";

function siblingNode(id: string, parent_id: string | null): ActivityNode {
  return { id, name: id, parent_id };
}

function twelveSiblings(): ActivityNode[] {
  return [
    { id: "root", name: "Orchestrator", parent_id: null },
    ...Array.from({ length: 12 }, (_, index) =>
      siblingNode(`agent-${String(index).padStart(2, "0")}`, "root"),
    ),
  ];
}

function segmentsTouchRect(
  a: GraphPoint,
  b: GraphPoint,
  rect: { x: number; y: number; width: number; height: number },
): boolean {
  const minX = Math.min(a.x, b.x);
  const maxX = Math.max(a.x, b.x);
  const minY = Math.min(a.y, b.y);
  const maxY = Math.max(a.y, b.y);
  const eps = 1e-6;
  return (
    maxX >= rect.x - eps &&
    minX <= rect.x + rect.width + eps &&
    maxY >= rect.y - eps &&
    minY <= rect.y + rect.height + eps
  );
}

function assertEdgesClean(layout: GraphLayout): void {
  for (const edge of layout.edges) {
    assert.ok(edge.points.length >= 2, `${edge.id} has too few points`);
    const first = edge.points[0];
    const last = edge.points[edge.points.length - 1];
    assert.equal(first.x, edge.from.x + edge.from.width / 2);
    assert.equal(first.y, edge.from.y + edge.from.height);
    assert.equal(last.x, edge.to.x + edge.to.width / 2);
    assert.equal(last.y, edge.to.y);

    for (let i = 0; i < edge.points.length - 1; i += 1) {
      const a = edge.points[i];
      const b = edge.points[i + 1];
      assert.ok(
        a.x === b.x || a.y === b.y,
        `${edge.id} segment ${i} is not orthogonal`,
      );
      for (const other of layout.nodes) {
        const id = other.node.id;
        if (id === edge.from.node.id || id === edge.to.node.id) continue;
        assert.equal(
          segmentsTouchRect(a, b, other),
          false,
          `${edge.id} segment ${i} crosses ${id}`,
        );
      }
    }
  }
}

test("12 leaf siblings wrap into a bounded multi-row grid", () => {
  const input = twelveSiblings();
  const layout = buildGraphLayout(input);

  assert.equal(layout.nodes.length, 13);
  assert.ok(layout.width <= 800, `layout width ${layout.width} exceeded 800`);

  const root = layout.nodes.find((node) => node.node.id === "root");
  assert.ok(root);
  assert.equal(root.depth, 0);

  const children = layout.nodes.filter((node) => node.depth === 1);
  assert.equal(children.length, 12);

  const rowCounts = new Map<number, number>();
  for (const child of children) {
    rowCounts.set(child.y, (rowCounts.get(child.y) ?? 0) + 1);
  }
  assert.ok(rowCounts.size >= 3, `expected multiple rows, got ${rowCounts.size}`);
  assert.ok(rowCounts.size === 3);
  for (const count of rowCounts.values()) assert.ok(count <= 4);

  // Parent sits centered above the children block.
  const left = Math.min(...children.map((node) => node.x));
  const right = Math.max(...children.map((node) => node.x + node.width));
  const rootCenter = root.x + root.width / 2;
  assert.ok(Math.abs(rootCenter - (left + right) / 2) < 1e-6);
  assert.ok(root.y + root.height < Math.min(...children.map((node) => node.y)));

  // Every node appears exactly once.
  const ids = layout.nodes.map((node) => node.node.id);
  assert.equal(new Set(ids).size, 13);
  assert.deepEqual([...ids].sort(), input.map((node) => node.id).sort());

  // Every non-root has exactly one incoming edge with the stable id.
  for (const child of children) {
    const incoming = layout.edges.filter(
      (edge) => edge.to.node.id === child.node.id,
    );
    assert.equal(incoming.length, 1);
    assert.equal(incoming[0].id, `root->${child.node.id}`);
  }
  assert.equal(layout.edges.length, 12);

  // Height accounts for the last wrapped row.
  const bottom = Math.max(...layout.nodes.map((node) => node.y + node.height));
  assert.equal(layout.height, bottom);
  assert.ok(layout.height > GRAPH_NODE_HEIGHT * 3);

  assertEdgesClean(layout);
});

test("layout is deterministic for the same input and order-independent siblings", () => {
  const input = twelveSiblings();
  const first = buildGraphLayout(input);
  const second = buildGraphLayout(input);
  const reversed = buildGraphLayout([input[0], ...input.slice(1).reverse()]);

  assert.equal(JSON.stringify(first), JSON.stringify(second));
  assert.equal(JSON.stringify(first), JSON.stringify(reversed));
});

test("cycles, missing parents and self-parents become roots", () => {
  const input: ActivityNode[] = [
    { id: "cycle-a", name: "A", parent_id: "cycle-b" },
    { id: "cycle-b", name: "B", parent_id: "cycle-a" },
    { id: "missing", name: "C", parent_id: "nope" },
    { id: "self", name: "D", parent_id: "self" },
  ];
  const layout = buildGraphLayout(input);

  assert.equal(layout.nodes.length, 4);
  assert.equal(layout.edges.length, 0);
  for (const node of layout.nodes) assert.equal(node.depth, 0);
});

test("nested wrapped subtrees route edges without crossing cards", () => {
  const input: ActivityNode[] = [
    { id: "root", name: "Orchestrator", parent_id: null },
    ...Array.from({ length: 6 }, (_, index) =>
      siblingNode(`branch-${index}`, "root"),
    ),
    ...Array.from({ length: 6 }, (_, index) =>
      siblingNode(`leaf-a-${index}`, "branch-0"),
    ),
    siblingNode("leaf-b-0", "branch-1"),
    siblingNode("leaf-b-1", "branch-1"),
  ];
  const layout = buildGraphLayout(input);

  assert.equal(layout.nodes.length, input.length);
  assert.equal(new Set(layout.nodes.map((node) => node.node.id)).size, input.length);
  assert.equal(layout.edges.length, input.length - 1);

  const branch0Leaves = layout.nodes.filter((node) =>
    node.node.id.startsWith("leaf-a-"),
  );
  assert.ok(new Set(branch0Leaves.map((node) => node.y)).size >= 2);

  assertEdgesClean(layout);

  // Node dimensions stay at the exported card contract.
  for (const node of layout.nodes) {
    assert.equal(node.width, GRAPH_NODE_WIDTH);
    assert.equal(node.height, GRAPH_NODE_HEIGHT);
  }
});
