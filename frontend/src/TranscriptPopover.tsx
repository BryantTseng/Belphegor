import { useLayoutEffect, useRef, useState } from "react";
import type { PointerEvent as ReactPointerEvent } from "react";
import { createPortal } from "react-dom";
import { Transcript } from "./Transcript";
import type { ActivityNode } from "./types";

const VIEWPORT_MARGIN = 8;
const ANCHOR_GAP = 10;
const MAX_WIDTH = 420;
const ASSUMED_HEIGHT = 360;

interface Props {
  cardId: string;
  boardId: string | null;
  node: ActivityNode;
  anchor: DOMRect;
  onPointerEnter?: () => void;
  onPointerLeave?: () => void;
  /** Reports the popover's own rect so the drawer can keep it open across the gap. */
  onRectChange?: (rect: DOMRect | null) => void;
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
  onPointerEnter,
  onPointerLeave,
  onRectChange,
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
  const width = Math.min(MAX_WIDTH, viewportWidth - VIEWPORT_MARGIN * 2);
  const estimatedHeight = height || ASSUMED_HEIGHT;

  // Prefer the right side of the node, fall back to the left when it cannot fit.
  const fitsRight = anchor.right + ANCHOR_GAP + width <= viewportWidth - VIEWPORT_MARGIN;
  const preferredLeft = fitsRight ? anchor.right + ANCHOR_GAP : anchor.left - ANCHOR_GAP - width;
  const left = Math.max(
    VIEWPORT_MARGIN,
    Math.min(preferredLeft, viewportWidth - width - VIEWPORT_MARGIN),
  );
  const top = Math.max(
    VIEWPORT_MARGIN,
    Math.min(anchor.top, viewportHeight - estimatedHeight - VIEWPORT_MARGIN),
  );

  const label = node.name?.trim() || node.id;

  return createPortal(
    <div
      ref={ref}
      className="kb-transcript-popover"
      role="region"
      aria-label={`Live preview for ${label} (${node.id})`}
      onPointerEnter={handlePointerEnter}
      onPointerLeave={handlePointerLeave}
      style={{
        position: "fixed",
        left: `${left}px`,
        top: `${top}px`,
        width: `${width}px`,
        maxHeight: `${viewportHeight - VIEWPORT_MARGIN * 2}px`,
      }}
    >
      <Transcript cardId={cardId} boardId={boardId} node={node} variant="preview" />
    </div>,
    document.body,
  );
}
