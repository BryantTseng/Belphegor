import { useEffect, useState } from "react";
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

/** Escape-to-close for drawers/modals. */
export function useEscape(enabled: boolean, onEscape: () => void): void {
  useEffect(() => {
    if (!enabled) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.stopPropagation();
        onEscape();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [enabled, onEscape]);
}
