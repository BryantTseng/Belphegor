import { useEffect, useRef, useState } from "react";
import type { MouseEvent as ReactMouseEvent } from "react";
import { createPortal } from "react-dom";
import { useEscape } from "../hooks";
import { stepZoom, toggleZoom, zoomFromWheel } from "../imageZoom";

/** What the lightbox is currently showing: a raster source or a live SVG node. */
export interface ImageLightboxTarget {
  src?: string;
  svg?: SVGSVGElement;
  alt?: string;
}

interface Props {
  target: ImageLightboxTarget | null;
  onClose: () => void;
}

interface Offset {
  x: number;
  y: number;
}

interface DragOrigin {
  startX: number;
  startY: number;
  originX: number;
  originY: number;
}

const DRAG_THRESHOLD = 3;

/**
 * Full-screen viewer for report images and diagrams. Wheel/keys change zoom,
 * click drags to pan, and a click on the visual toggles fit <-> ~2x. Portaled to
 * <body> so the drawer's scroll container cannot clip it.
 */
export function ImageLightbox({ target, onClose }: Props) {
  const overlayRef = useRef<HTMLDivElement>(null);
  const svgHostRef = useRef<HTMLDivElement>(null);
  const closeButtonRef = useRef<HTMLButtonElement>(null);

  const [scale, setScale] = useState(1);
  const [offset, setOffset] = useState<Offset>({ x: 0, y: 0 });
  const [dragging, setDragging] = useState(false);

  const dragRef = useRef<DragOrigin | null>(null);
  const movedRef = useRef(false);

  const open = target !== null;
  useEscape(open, onClose);

  // A fresh target always opens fitted and centred.
  useEffect(() => {
    setScale(1);
    setOffset({ x: 0, y: 0 });
    setDragging(false);
    dragRef.current = null;
    movedRef.current = false;
  }, [target?.src, target?.svg]);

  // Clone the clicked SVG into the stage; React never owns the inner node.
  useEffect(() => {
    const host = svgHostRef.current;
    if (!host || !target?.svg) return;
    host.replaceChildren(target.svg.cloneNode(true));
  }, [target?.svg]);

  // Lock body scroll while open and give the close button focus.
  useEffect(() => {
    if (!open) return;
    const body = document.body;
    const previousOverflow = body.style.overflow;
    const previousFocus = document.activeElement;
    body.style.overflow = "hidden";
    closeButtonRef.current?.focus();
    return () => {
      body.style.overflow = previousOverflow;
      if (previousFocus instanceof HTMLElement && previousFocus.isConnected) {
        previousFocus.focus();
      }
    };
  }, [open]);

  // Minimal focus trap: the close button is the only focusable control, so
  // Tab/Shift+Tab stay inside the dialog instead of reaching the page behind.
  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Tab") return;
      event.preventDefault();
      closeButtonRef.current?.focus();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open]);

  // Native listener so the wheel can preventDefault (React's is passive).
  useEffect(() => {
    const overlay = overlayRef.current;
    if (!open || !overlay) return;
    const onWheel = (event: WheelEvent) => {
      event.preventDefault();
      setScale((current) => zoomFromWheel(current, event.deltaY));
    };
    overlay.addEventListener("wheel", onWheel, { passive: false });
    return () => overlay.removeEventListener("wheel", onWheel);
  }, [open]);

  // Keyboard zoom; Escape is handled by the shared overlay stack.
  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "+" || event.key === "=") {
        event.preventDefault();
        setScale((current) => stepZoom(current, "in"));
      } else if (event.key === "-" || event.key === "_") {
        event.preventDefault();
        setScale((current) => stepZoom(current, "out"));
      } else if (event.key === "0") {
        event.preventDefault();
        setScale(1);
        setOffset({ x: 0, y: 0 });
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open]);

  // Pan while the mouse button is held; window listeners keep tracking outside.
  useEffect(() => {
    if (!dragging) return;
    const onMouseMove = (event: MouseEvent) => {
      const drag = dragRef.current;
      if (!drag) return;
      const dx = event.clientX - drag.startX;
      const dy = event.clientY - drag.startY;
      if (Math.abs(dx) > DRAG_THRESHOLD || Math.abs(dy) > DRAG_THRESHOLD) {
        movedRef.current = true;
      }
      setOffset({ x: drag.originX + dx, y: drag.originY + dy });
    };
    const onMouseUp = () => {
      dragRef.current = null;
      setDragging(false);
    };
    window.addEventListener("mousemove", onMouseMove);
    window.addEventListener("mouseup", onMouseUp);
    return () => {
      window.removeEventListener("mousemove", onMouseMove);
      window.removeEventListener("mouseup", onMouseUp);
    };
  }, [dragging]);

  const handleOverlayClick = (event: ReactMouseEvent<HTMLDivElement>): void => {
    if (event.target === event.currentTarget) onClose();
  };

  const handleStageMouseDown = (event: ReactMouseEvent<HTMLDivElement>): void => {
    if (event.button !== 0) return;
    event.preventDefault();
    dragRef.current = {
      startX: event.clientX,
      startY: event.clientY,
      originX: offset.x,
      originY: offset.y,
    };
    movedRef.current = false;
    setDragging(true);
  };

  const handleStageClick = (event: ReactMouseEvent<HTMLDivElement>): void => {
    // The click that ends a pan is not a tap.
    if (movedRef.current) {
      movedRef.current = false;
      return;
    }
    // Empty backdrop area (the stage itself) closes the viewer.
    if (event.target === event.currentTarget) {
      onClose();
      return;
    }
    setScale((current) => toggleZoom(current));
    setOffset({ x: 0, y: 0 });
  };

  if (!target) return null;

  const transform = `translate(${offset.x}px, ${offset.y}px) scale(${scale})`;

  return createPortal(
    <div
      ref={overlayRef}
      className="kb-lightbox"
      role="dialog"
      aria-modal="true"
      aria-label="Image viewer"
      onClick={handleOverlayClick}
    >
      <button
        ref={closeButtonRef}
        className="kb-lightbox-close"
        type="button"
        aria-label="Close image viewer"
        onClick={onClose}
      >
        ×
      </button>
      <div
        className={dragging ? "kb-lightbox-stage dragging" : "kb-lightbox-stage"}
        onMouseDown={handleStageMouseDown}
        onClick={handleStageClick}
      >
        {target.svg ? (
          <div ref={svgHostRef} style={{ transform }} />
        ) : target.src ? (
          <img src={target.src} alt={target.alt ?? "Report image"} draggable={false} style={{ transform }} />
        ) : null}
      </div>
      <div className="kb-lightbox-hint">Scroll to zoom · drag to pan · Esc to close</div>
    </div>,
    document.body,
  );
}
