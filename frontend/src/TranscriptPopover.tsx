import { useLayoutEffect, useRef, useState } from "react";
import type { PointerEvent as ReactPointerEvent } from "react";
import { createPortal } from "react-dom";
import { Transcript } from "./Transcript";
import type { ActivityNode } from "./types";
import type { RunBadge } from "./runLabel";
import { placePreview } from "./hoverIntent";
import type { RectLike } from "./hoverIntent";

const VIEWPORT_MARGIN = 8;
const MAX_WIDTH = 420;
const ASSUMED_HEIGHT = 360;

interface Props {
  cardId: string;
  boardId: string | null;
  node: ActivityNode;
  anchor: DOMRect;
  /** The drawer/graph region the preview must stay inside. Defaults to the viewport. */
  bounds?: DOMRect | null;
  onPointerEnter?: () => void;
  onPointerLeave?: () => void;
  /** Reports the popover's own rect so the drawer can keep it open across the gap. */
  onRectChange?: (rect: DOMRect | null) => void;
  /** Render above the expanded graph overlay (z-index 1300). */
  elevated?: boolean;
  /** Run attribution chip shown in the preview header (Agents view only). */
  runBadge?: RunBadge | null;
}

/**
 * Floating live transcript preview shown while a subagent node is hovered.
 * Portaled to <body> so the drawer's scroll container cannot clip it.
 */
export function TranscriptPopover({
  cardId,
  boardId,
  node,
  anchor,
  bounds,
  onPointerEnter,
  onPointerLeave,
  onRectChange,
  elevated = false,
  runBadge = null,
}: Props) {
  const ref = useRef<HTMLDivElement>(null);
  const [height, setHeight] = useState(0);

  // Track the real height so the wrapper can be clamped inside the viewport,
  // and report the rect so the drawer knows when the pointer is over it.
  useLayoutEffect(() => {
    const element = ref.current;
    if (!element) return;
    const update = () => {
      const rect = element.getBoundingClientRect();
      setHeight(rect.height);
      onRectChange?.(rect);
    };
    update();
    let observer: ResizeObserver | undefined;
    if (typeof ResizeObserver !== "undefined") {
      observer = new ResizeObserver(update);
      observer.observe(element);
    }
    return () => {
      observer?.disconnect();
      onRectChange?.(null);
    };
  }, [node.id, onRectChange]);

  const handlePointerEnter = (_event: ReactPointerEvent<HTMLDivElement>) => {
    onPointerEnter?.();
  };
  const handlePointerLeave = (_event: ReactPointerEvent<HTMLDivElement>) => {
    onPointerLeave?.();
  };

  if (typeof document === "undefined" || typeof window === "undefined") return null;

  const viewportWidth = window.innerWidth;
  const viewportHeight = window.innerHeight;
  const viewport: RectLike = {
    left: 0,
    top: 0,
    right: viewportWidth,
    bottom: viewportHeight,
  };
  // Stay inside the drawer's graph area when provided, otherwise the viewport.
  const container: RectLike = bounds
    ? {
        left: Math.max(viewport.left, bounds.left),
        top: Math.max(viewport.top, bounds.top),
        right: Math.min(viewport.right, bounds.right),
        bottom: Math.min(viewport.bottom, bounds.bottom),
      }
    : viewport;
  const containerWidth = Math.max(0, container.right - container.left);
  const width = Math.max(
    0,
    Math.min(MAX_WIDTH, containerWidth - VIEWPORT_MARGIN * 2),
  );

  // Prefer right, then below, then above, and left only as a last resort.
  const placement = placePreview(anchor, viewport, bounds, {
    width,
    height: height || ASSUMED_HEIGHT,
  });

  const label = node.name?.trim() || node.id;
  const runSuffix = runBadge ? `, run ${runBadge.short}` : "";

  return createPortal(
    <div
      ref={ref}
      className={`kb-transcript-popover${elevated ? " kb-transcript-popover-elevated" : ""}`}
      role="region"
      aria-label={`Live preview for ${label} (${node.id})${runSuffix}`}
      data-side={placement.side}
      onPointerEnter={handlePointerEnter}
      onPointerLeave={handlePointerLeave}
      style={{
        position: "fixed",
        left: `${placement.left}px`,
        top: `${placement.top}px`,
        width: `${width}px`,
        maxHeight: `${placement.maxHeight}px`,
      }}
    >
      <Transcript
        cardId={cardId}
        boardId={boardId}
        node={node}
        variant="preview"
        runBadge={runBadge}
      />
    </div>,
    document.body,
  );
}
