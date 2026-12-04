import { useEffect, useRef, useState } from "react";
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
