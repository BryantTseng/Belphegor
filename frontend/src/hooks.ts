import { useCallback, useEffect, useRef, useState } from "react";
import type { PointerEventHandler } from "react";
import { canStartBoardPan, exceedsPanThreshold } from "./pan";
import { readCardHash } from "./utils";

/** Deep link <-> drawer state. Listens to both pushState-ish changes and hashchange. */
export function useHashCardId(): string | null {
  const [cardId, setCardId] = useState<string | null>(() => readCardHash());
  useEffect(() => {
    const sync = () => setCardId(readCardHash());
    window.addEventListener("hashchange", sync);
    window.addEventListener("popstate", sync);
    return () => {
      window.removeEventListener("hashchange", sync);
      window.removeEventListener("popstate", sync);
    };
  }, []);
  return cardId;
}

/** Ticking clock for elapsed-time labels while something is live. */
export function useNow(enabled: boolean, intervalMs = 1000): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!enabled) return;
    const id = window.setInterval(() => setNow(Date.now()), intervalMs);
    return () => window.clearInterval(id);
  }, [enabled, intervalMs]);
  return now;
}

type EscapeHandler = () => void;

// Newest overlay gets Escape first (command palette over card drawer, etc.).
const escapeHandlers: EscapeHandler[] = [];
let escapeListenerAttached = false;

function onGlobalEscape(event: KeyboardEvent): void {
  if (event.key !== "Escape") return;
  const handler = escapeHandlers[escapeHandlers.length - 1];
  if (!handler) return;
  event.preventDefault();
  event.stopImmediatePropagation();
  handler();
}

function attachEscapeListener(): void {
  if (escapeListenerAttached) return;
  window.addEventListener("keydown", onGlobalEscape, true);
  escapeListenerAttached = true;
}

function detachEscapeListener(): void {
  if (escapeHandlers.length > 0 || !escapeListenerAttached) return;
  window.removeEventListener("keydown", onGlobalEscape, true);
  escapeListenerAttached = false;
}

/**
 * Escape-to-close with a small overlay stack. Only the most recently opened
 * enabled overlay handles Escape; handler identity changes do not reorder the
 * stack. The global capture listener unregisters when the stack is empty.
 */
export function useEscape(enabled: boolean, onEscape: () => void): void {
  const handlerRef = useRef(onEscape);

  useEffect(() => {
    handlerRef.current = onEscape;
  }, [onEscape]);

  useEffect(() => {
    if (!enabled) return;
    const entry: EscapeHandler = () => handlerRef.current();
    escapeHandlers.push(entry);
    attachEscapeListener();
    return () => {
      const index = escapeHandlers.lastIndexOf(entry);
      if (index >= 0) escapeHandlers.splice(index, 1);
      detachEscapeListener();
    };
  }, [enabled]);
}

interface BoardPanGesture {
  container: HTMLElement;
  pointerId: number;
  startX: number;
  startY: number;
  startScrollLeft: number;
  startScrollTop: number;
  moved: boolean;
}

/**
 * Click-drag panning for a horizontal board scroller. A press on empty board
 * surface starts a gesture once the pointer travels past the threshold; cards,
 * controls, links and touch pointers keep their native behaviour. Returns a
 * pointerdown handler for the scroll container and whether a pan is active.
 */
export function useBoardPan(): {
  onPointerDown: PointerEventHandler<HTMLElement>;
  panning: boolean;
} {
  const [panning, setPanning] = useState(false);
  const gestureRef = useRef<BoardPanGesture | null>(null);
  const cleanupRef = useRef<(() => void) | null>(null);

  const endGesture = useCallback(() => {
    cleanupRef.current?.();
    cleanupRef.current = null;
    gestureRef.current = null;
    setPanning(false);
  }, []);

  useEffect(() => endGesture, [endGesture]);

  const onPointerDown = useCallback<PointerEventHandler<HTMLElement>>((event) => {
    if (
      !canStartBoardPan(event.target, {
        button: event.button,
        pointerType: event.pointerType,
        ctrlKey: event.ctrlKey,
        metaKey: event.metaKey,
      })
    ) {
      return;
    }

    const container = event.currentTarget;
    if (
      container.scrollWidth <= container.clientWidth &&
      container.scrollHeight <= container.clientHeight
    ) {
      return;
    }

    // Drop any gesture still attached from a previous press.
    cleanupRef.current?.();
    cleanupRef.current = null;

    const gesture: BoardPanGesture = {
      container,
      pointerId: event.pointerId,
      startX: event.clientX,
      startY: event.clientY,
      startScrollLeft: container.scrollLeft,
      startScrollTop: container.scrollTop,
      moved: false,
    };
    gestureRef.current = gesture;

    const onMove = (move: PointerEvent): void => {
      if (move.pointerId !== gesture.pointerId) return;
      const dx = move.clientX - gesture.startX;
      const dy = move.clientY - gesture.startY;
      if (!gesture.moved && !exceedsPanThreshold(dx, dy)) return;
      gesture.moved = true;
      setPanning(true);
      move.preventDefault();
      gesture.container.scrollLeft = gesture.startScrollLeft - dx;
      gesture.container.scrollTop = gesture.startScrollTop - dy;
    };

    const cleanup = (): void => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", stop);
      window.removeEventListener("pointercancel", stop);
      window.removeEventListener("blur", stop);
    };

    const stop = (): void => {
      cleanupRef.current = null;
      gestureRef.current = null;
      cleanup();
      setPanning(false);
    };

    cleanupRef.current = cleanup;
    window.addEventListener("pointermove", onMove, { passive: false });
    window.addEventListener("pointerup", stop);
    window.addEventListener("pointercancel", stop);
    window.addEventListener("blur", stop);
  }, []);

  return { onPointerDown, panning };
}
