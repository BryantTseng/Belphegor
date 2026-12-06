import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import type { ActivityNode } from "./types";
import { EmptyState } from "./components/Shared";
import { buildGraphLayout, graphTopologySignature } from "./graphLayout";
import type { GraphLayout, PositionedNode } from "./graphLayout";
import {
  EXPANDED_PADDING,
  MAX_EXPANDED_SCALE,
  fitScale,
} from "./graphScale";
import { useEscape } from "./hooks";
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

const SCROLL_PADDING = 24;

type Tone = "live" | "ok" | "error" | "idle";

type GraphHover = (
  nodeId: string | null,
  anchor?: DOMRect | null,
  point?: { x: number; y: number } | null,
) => void;

const DOT_FILL: Record<Tone, string> = {
  live: "var(--kb-live, var(--green))",
  ok: "var(--kb-done, var(--accent))",
  error: "var(--red)",
  idle: "var(--kb-idle, var(--yellow))",
};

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

/**
 * Shared SVG graph markup for inline and expanded views. Node geometry comes
 * from the stable layout, while labels read the freshest node by id so polling
 * updates never trigger a relayout.
 */
function GraphSvg(props: {
  layout: GraphLayout;
  latest: Map<string, ActivityNode>;
  selectedId: string | null;
  previewId: string | null;
  onSelect: (nodeId: string) => void;
  onHover?: GraphHover;
  now: number;
  scale: number;
}) {
  const { layout, latest, selectedId, previewId, onSelect, onHover, now, scale } =
    props;

  return (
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
              data-node-id={positioned.node.id}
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
  );
}

function GraphLegend() {
  return (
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
  );
}

export function AgentGraph(props: {
  nodes: ActivityNode[];
  selectedId: string | null;
  onSelect: (nodeId: string) => void;
  now: number;
  className?: string;
  previewId?: string | null;
  onHover?: GraphHover;
  onExpandedChange?: (expanded: boolean) => void;
}) {
  const {
    nodes,
    selectedId,
    onSelect,
    now,
    className,
    previewId = null,
    onHover,
    onExpandedChange,
  } = props;

  const signature = graphTopologySignature(nodes);
  // Layout depends only on topology; label-only polling rerenders below.
  const layout = useMemo(() => buildGraphLayout(nodes), [signature]);

  const [scale, setScale] = useState(1);
  const [expanded, setExpanded] = useState(false);
  const [expandedScale, setExpandedScale] = useState(1);
  const scrollRef = useRef<HTMLDivElement>(null);
  const expandedScrollRef = useRef<HTMLDivElement>(null);
  const expandButtonRef = useRef<HTMLButtonElement>(null);
  const closeButtonRef = useRef<HTMLButtonElement>(null);
  const wasExpandedRef = useRef(false);
  const pendingFocusNodeRef = useRef<string | null>(null);

  const fitToWidth = useCallback(() => {
    const element = scrollRef.current;
    if (!element) return;
    const available = Math.max(0, element.clientWidth - SCROLL_PADDING);
    setScale(fitScale({ availableWidth: available, contentWidth: layout.width }));
  }, [layout.width]);

  useEffect(() => {
    fitToWidth();
    const element = scrollRef.current;
    if (!element || typeof ResizeObserver === "undefined") return;

    const observer = new ResizeObserver(() => fitToWidth());
    observer.observe(element);
    return () => observer.disconnect();
  }, [fitToWidth]);

  const fitExpanded = useCallback(() => {
    const element = expandedScrollRef.current;
    if (!element) return;
    const availableWidth = Math.max(0, element.clientWidth - EXPANDED_PADDING);
    const availableHeight = Math.max(0, element.clientHeight - EXPANDED_PADDING);
    setExpandedScale(
      fitScale({
        availableWidth,
        contentWidth: layout.width,
        availableHeight,
        contentHeight: layout.height,
        maxScale: MAX_EXPANDED_SCALE,
      }),
    );
  }, [layout.width, layout.height]);

  useEffect(() => {
    if (!expanded) return;
    fitExpanded();
    const element = expandedScrollRef.current;
    if (!element || typeof ResizeObserver === "undefined") return;

    const observer = new ResizeObserver(() => fitExpanded());
    observer.observe(element);
    return () => observer.disconnect();
  }, [expanded, fitExpanded]);

  // Close the overlay if the graph empties out beneath it.
  useEffect(() => {
    if (expanded && layout.nodes.length === 0) setExpanded(false);
  }, [expanded, layout.nodes.length]);

  useEscape(expanded, () => setExpanded(false));

  // Report overlay state so the drawer can clamp previews to the viewport and
  // allow previewing the pinned node while expanded.
  useEffect(() => {
    onExpandedChange?.(expanded);
  }, [expanded, onExpandedChange]);

  // Cmd/Ctrl+K opens BoardPage's command palette; dismiss the overlay so it is
  // not opened invisibly beneath it. BoardPage must still receive the key.
  useEffect(() => {
    if (!expanded) return;
    const onKeyDown = (event: KeyboardEvent) => {
      const mod = event.metaKey || event.ctrlKey;
      if (mod && !event.altKey && event.key.toLowerCase() === "k") {
        setExpanded(false);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [expanded]);

  // Focus the close button on open, then hand focus back on close. Selecting a
  // node moves focus to its inline counterpart; other dismissals use Expand.
  useEffect(() => {
    if (expanded) {
      closeButtonRef.current?.focus();
    } else if (wasExpandedRef.current) {
      const pendingId = pendingFocusNodeRef.current;
      pendingFocusNodeRef.current = null;
      let target: SVGGElement | null = null;
      if (pendingId !== null) {
        const container = scrollRef.current;
        const nodes = container?.querySelectorAll<SVGGElement>("[data-node-id]");
        if (nodes) {
          for (const node of nodes) {
            if (node.getAttribute("data-node-id") === pendingId) {
              target = node;
              break;
            }
          }
        }
      }
      if (target) {
        target.focus();
      } else {
        expandButtonRef.current?.focus();
      }
    }
    wasExpandedRef.current = expanded;
  }, [expanded]);

  // Lock background scrolling while the overlay is open.
  useEffect(() => {
    if (!expanded) return;
    const previous = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => {
      document.body.style.overflow = previous;
    };
  }, [expanded]);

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

  const selectExpanded = (nodeId: string) => {
    pendingFocusNodeRef.current = nodeId;
    onSelect(nodeId);
    setExpanded(false);
  };

  const overlay = expanded
    ? createPortal(
        <div
          className="kb-graph-overlay-backdrop"
          onMouseDown={(event) => {
            if (event.target === event.currentTarget) setExpanded(false);
          }}
        >
          <div
            className="kb-graph-overlay-panel"
            role="dialog"
            aria-modal="true"
            aria-label="Agent graph"
          >
            <div className="kb-graph-overlay-head">
              <div className="kb-graph-overlay-title">
                <h2>Agent graph</h2>
                <span className="kb-graph-overlay-meta">
                  {layout.nodes.length} nodes
                </span>
              </div>
              <button
                ref={closeButtonRef}
                type="button"
                className="kb-btn kb-btn-sm kb-graph-overlay-close"
                onClick={() => setExpanded(false)}
                aria-label="Close expanded graph"
                title="Close (Esc)"
              >
                ✕
              </button>
            </div>
            <div className="kb-graph-overlay-body">
              <div
                className="kb-graph-scroll kb-graph-scroll-expanded"
                ref={expandedScrollRef}
              >
                <GraphSvg
                  layout={layout}
                  latest={latest}
                  selectedId={selectedId}
                  previewId={previewId}
                  onSelect={selectExpanded}
                  onHover={onHover}
                  now={now}
                  scale={expandedScale}
                />
              </div>
            </div>
            <div className="kb-graph-overlay-foot">
              <GraphLegend />
            </div>
          </div>
        </div>,
        document.body,
      )
    : null;

  return (
    <div className={rootClass}>
      <div className="kb-graph-toolbar" role="toolbar" aria-label="Graph actions">
        <button
          ref={expandButtonRef}
          type="button"
          className="kb-btn kb-btn-sm"
          onClick={() => {
            onHover?.(null);
            setExpanded(true);
          }}
        >
          ⤢ Expand
        </button>
      </div>

      <div className="kb-graph-scroll" ref={scrollRef}>
        <GraphSvg
          layout={layout}
          latest={latest}
          selectedId={selectedId}
          previewId={previewId}
          onSelect={onSelect}
          onHover={onHover}
          now={now}
          scale={scale}
        />
      </div>

      <GraphLegend />

      {overlay}
    </div>
  );
}
