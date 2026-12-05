import { useLayoutEffect, useRef, useState } from "react";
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
}

/**
 * Floating live transcript preview shown while a subagent node is hovered.
 * Portaled to <body> so the drawer's scroll container cannot clip it.
 */
export function TranscriptPopover({ cardId, boardId, node, anchor }: Props) {
  const ref = useRef<HTMLDivElement>(null);
  const [height, setHeight] = useState(0);

  // Track the real height so the wrapper can be clamped inside the viewport.
  useLayoutEffect(() => {
    const element = ref.current;
    if (!element) return;
    const update = () => setHeight(element.getBoundingClientRect().height);
    update();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(update);
    observer.observe(element);
    return () => observer.disconnect();
  }, [node.id]);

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
