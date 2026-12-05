import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { ActivityNode } from "./types";
import { EmptyState } from "./components/Shared";
import { buildGraphLayout, graphTopologySignature } from "./graphLayout";
import type { PositionedNode } from "./graphLayout";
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

const MIN_SCALE = 0.4;
const MAX_SCALE = 2;
const ZOOM_STEP = 1.2;
const SCROLL_PADDING = 24;

type Tone = "live" | "ok" | "error" | "idle";

const DOT_FILL: Record<Tone, string> = {
  live: "var(--kb-live, var(--green))",
  ok: "var(--kb-done, var(--accent))",
  error: "var(--red)",
  idle: "var(--kb-idle, var(--yellow))",
};

function clampZoom(value: number): number {
  return Math.max(MIN_SCALE, Math.min(MAX_SCALE, value));
}

/** Fit never magnifies past 100% and never shrinks below the zoom floor. */
function fitScale(available: number, contentWidth: number): number {
  if (available <= 0 || contentWidth <= 0) return 1;
  return Math.max(MIN_SCALE, Math.min(1, available / contentWidth));
}

function toneOf(node: ActivityNode): Tone {
  if (isNodeLive(node)) return "live";
  if (isNodeError(node)) return "error";
  if (isNodeSuccess(node)) return "ok";
  return "idle";
}

function truncate(value: string, max: number): string {
  const text = value.trim();
  if (text.length <= max) return text;
  return `${text.slice(0, Math.max(0, max - 1)).trimEnd()}…`;
}

function nodeMeta(node: ActivityNode, now: number): string {
  const parts: string[] = [];
  parts.push(node.kind?.trim() || "agent");

  const model = node.model?.trim();
  if (model) parts.push(model);

  parts.push(fmtElapsed(elapsedMs(node.started_at, node.ended_at, now)));
  parts.push(`${fmtTokens(totalTokens(node))} tok`);
  if (node.cost_usd != null) parts.push(fmtCost(node.cost_usd));

  return parts.join(" · ");
}

/** Parent bottom-center to child top-center, bowed through a shared midline. */
function edgePath(from: PositionedNode, to: PositionedNode): string {
  const x1 = from.x + from.width / 2;
  const y1 = from.y + from.height;
  const x2 = to.x + to.width / 2;
  const y2 = to.y;
  const midY = y1 + (y2 - y1) / 2;
  return `M ${x1} ${y1} C ${x1} ${midY}, ${x2} ${midY}, ${x2} ${y2}`;
}

export function AgentGraph(props: {
  nodes: ActivityNode[];
  selectedId: string | null;
  onSelect: (nodeId: string) => void;
  now: number;
  className?: string;
  previewId?: string | null;
  onHover?: (
    nodeId: string | null,
    anchor?: DOMRect | null,
    point?: { x: number; y: number } | null,
  ) => void;
}) {
  const { nodes, selectedId, onSelect, now, className, previewId = null, onHover } = props;

  const signature = graphTopologySignature(nodes);
  // Layout depends only on topology; label-only polling rerenders below.
  const layout = useMemo(() => buildGraphLayout(nodes), [signature]);

  const [scale, setScale] = useState(1);
  const scrollRef = useRef<HTMLDivElement>(null);

  const fitToWidth = useCallback(() => {
    const element = scrollRef.current;
    if (!element) return;
    const available = Math.max(0, element.clientWidth - SCROLL_PADDING);
    setScale(fitScale(available, layout.width));
  }, [layout.width]);

  useEffect(() => {
    fitToWidth();
    const element = scrollRef.current;
    if (!element || typeof ResizeObserver === "undefined") return;

    const observer = new ResizeObserver(() => fitToWidth());
    observer.observe(element);
    return () => observer.disconnect();
  }, [fitToWidth]);

  const rootClass = className ? `kb-graph ${className}` : "kb-graph";

  if (layout.nodes.length === 0) {
    return (
      <div className={`${rootClass} kb-graph-empty`}>
        <EmptyState>No agents spawned yet.</EmptyState>
      </div>
    );
  }

  // The layout memo keeps old node objects for identical topology; read the
  // freshest fields by id so state/tokens/elapsed labels still update on poll.
  const latest = new Map<string, ActivityNode>();
  for (const node of nodes) {
    if (!latest.has(node.id)) latest.set(node.id, node);
  }

  return (
    <div className={rootClass}>
      <div className="kb-graph-toolbar" role="toolbar" aria-label="Graph zoom">
        <button
          type="button"
          className="kb-btn kb-btn-sm"
          onClick={() => setScale((value) => clampZoom(value / ZOOM_STEP))}
          aria-label="Zoom out"
          title="Zoom out"
        >
          −
        </button>
        <span className="kb-graph-zoom" aria-live="polite">
          {Math.round(scale * 100)}%
        </span>
        <button
          type="button"
          className="kb-btn kb-btn-sm"
          onClick={() => setScale((value) => clampZoom(value * ZOOM_STEP))}
          aria-label="Zoom in"
          title="Zoom in"
        >
          +
        </button>
        <button
          type="button"
          className="kb-btn kb-btn-sm"
          onClick={fitToWidth}
          aria-label="Fit graph to width"
          title="Fit graph to width"
        >
          Fit
        </button>
      </div>

      <div className="kb-graph-scroll" ref={scrollRef} style={{ overflow: "auto" }}>
        <svg
          className="kb-graph-svg"
          role="group"
          aria-label="Spawned agent graph"
          width={Math.max(1, layout.width * scale)}
          height={Math.max(1, layout.height * scale)}
        >
          <g transform={`scale(${scale})`}>
            {layout.edges.map((edge) => {
              const active = selectedId !== null && edge.to.node.id === selectedId;
              return (
                <path
                  key={edge.id}
                  className={`kb-graph-edge${active ? " kb-graph-edge-active" : ""}`}
                  d={edgePath(edge.from, edge.to)}
                  fill="none"
                />
              );
            })}

            {layout.nodes.map((positioned) => {
              const activity = latest.get(positioned.node.id) ?? positioned.node;
              const selected = selectedId === positioned.node.id;
              const previewed = previewId === positioned.node.id;
              const tone = toneOf(activity);
              const name = activity.name?.trim() || activity.id;
              const kind = activity.kind?.trim() || "agent";
              const state = activity.state?.trim() || "unknown";
              const model = activity.model?.trim();
              const title = truncate(name, 18);
              const meta = truncate(nodeMeta(activity, now), 24);
              const classes = [
                "kb-graph-node",
                tone === "live" ? "kb-graph-node-live" : "",
                selected ? "kb-graph-node-active" : "",
                previewed ? "kb-graph-node-preview" : "",
              ]
                .filter(Boolean)
                .join(" ");

              return (
                <g
                  key={positioned.node.id}
                  className={classes}
                  transform={`translate(${positioned.x} ${positioned.y})`}
                  role="button"
                  tabIndex={0}
                  aria-pressed={selected}
                  aria-label={`${name}, ${kind}, ${state}${model ? `, ${model}` : ""}`}
                  onMouseEnter={(event) =>
                    onHover?.(positioned.node.id, event.currentTarget.getBoundingClientRect())
                  }
                  onMouseLeave={(event) =>
                    onHover?.(null, undefined, { x: event.clientX, y: event.clientY })
                  }
                  onClick={() => onSelect(positioned.node.id)}
                  onKeyDown={(event) => {
                    if (event.key === "Enter" || event.key === " ") {
                      event.preventDefault();
                      onSelect(positioned.node.id);
                    }
                  }}
                >
                  <rect
                    className="kb-graph-node-rect"
                    width={positioned.width}
                    height={positioned.height}
                    rx={8}
                    ry={8}
                  />
                  <circle
                    className={`kb-graph-node-dot kb-dot-${tone}`}
                    cx={14}
                    cy={18}
                    r={4}
                    style={{ fill: DOT_FILL[tone] }}
                    aria-hidden="true"
                  />
                  <text className="kb-graph-node-title" x={26} y={20}>
                    {title}
                  </text>
                  <text className="kb-graph-node-meta" x={12} y={35}>
                    {meta}
                  </text>
                </g>
              );
            })}
          </g>
        </svg>
      </div>

      <div className="kb-graph-legend" aria-label="Graph legend">
        <span className="kb-graph-legend-item">
          <span className="kb-dot kb-dot-live" aria-hidden="true" />
          Live
        </span>
        <span className="kb-graph-legend-item">
          <span className="kb-dot kb-dot-ok" aria-hidden="true" />
          Done
        </span>
        <span className="kb-graph-legend-item">
          <span className="kb-dot kb-dot-error" aria-hidden="true" />
          Failed
        </span>
        <span className="kb-graph-legend-item">
          <span className="kb-dot kb-dot-idle" aria-hidden="true" />
          Idle
        </span>
      </div>
    </div>
  );
}
