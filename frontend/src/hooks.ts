import { useCallback, useEffect, useRef, useState } from "react";
import type { PointerEventHandler } from "react";
import { diffNeedsActionBoards } from "./needActionAlert";
import { canStartBoardPan, exceedsPanThreshold } from "./pan";
import { installAudioUnlock, playNeedActionChime } from "./sound";
import type { Card } from "./types";
import { currentScheme, readCardHash } from "./utils";
import type { ColorScheme } from "./utils";

/** Live board color scheme; re-renders consumers on theme toggles. */
export function useColorScheme(): ColorScheme {
  const [scheme, setScheme] = useState<ColorScheme>(() => currentScheme());

  useEffect(() => {
    const sync = () => setScheme(currentScheme());
    window.addEventListener("belphegor:theme", sync);

    // Follow the OS preference only while the user has not made an explicit
    // choice. theme.js always stamps data-theme, so the choice lives in the
    // same localStorage key it reads.
    const hasExplicitChoice = (): boolean => {
      try {
        const stored = window.localStorage.getItem("belphegor.theme");
        return stored === "light" || stored === "dark";
      } catch {
        return false;
      }
    };
    let query: MediaQueryList | null = null;
    const onMediaChange = () => {
      if (hasExplicitChoice()) return;
      sync();
    };
    if (typeof window.matchMedia === "function") {
      query = window.matchMedia("(prefers-color-scheme: dark)");
      query.addEventListener("change", onMediaChange);
    }

    return () => {
      window.removeEventListener("belphegor:theme", sync);
      query?.removeEventListener("change", onMediaChange);
    };
  }, []);

  return scheme;
}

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

/** Ignore arrivals caused by the user's own list/drawer move or card create. */
const SELF_MOVE_SUPPRESS_MS = 15_000;
/** Coalesce a burst of arrivals into a single chime. */
const MIN_CHIME_GAP_MS = 3_000;

export interface NeedActionAlertParams {
  boards: ReadonlyArray<{ id: string; cards: ReadonlyArray<Card> }>;
  enabled: boolean;
  pausedBoardId?: string | null;
}

/**
 * Chime once when a card enters a needs-action column on any polled board.
 *
 * The baseline advances on every pass (including cold starts, muted spells and
 * paused boards), so resuming never replays arrivals that happened while the
 * alert was off. `suppress` marks a card the user just moved/created themselves
 * so the next poll for it stays silent.
 */
export function useNeedActionAlert(
  params: NeedActionAlertParams,
): { suppress: (cardId: string) => void } {
  const baselineRef = useRef<Map<string, Set<string>>>(new Map());
  const suppressedRef = useRef<Map<string, number>>(new Map());
  const lastChimeRef = useRef(0);

  const suppress = useCallback((cardId: string) => {
    suppressedRef.current.set(cardId, Date.now() + SELF_MOVE_SUPPRESS_MS);
  }, []);

  // Arm WebAudio on the first user gesture; the chime itself is deferred until
  // a poll observes a real arrival.
  useEffect(() => installAudioUnlock(), []);

  useEffect(() => {
    if (params.boards.length === 0) return;

    const { entered, next } = diffNeedsActionBoards(baselineRef.current, params.boards);
    // Advance before any early return: a cold start, a muted pass or a paused
    // board records current membership instead of replaying it later.
    baselineRef.current = next;

    const now = Date.now();

    // Drop expired self-move windows exactly once; still-active ones are only
    // consumed when their card actually arrives.
    for (const [cardId, expiry] of suppressedRef.current) {
      if (expiry <= now) suppressedRef.current.delete(cardId);
    }

    const candidates: string[] = [];
    for (const board of entered) {
      if (board.boardId === params.pausedBoardId) continue;
      for (const cardId of board.cardIds) {
        const expiry = suppressedRef.current.get(cardId);
        if (expiry !== undefined) {
          suppressedRef.current.delete(cardId);
          if (expiry > now) continue;
        }
        candidates.push(cardId);
      }
    }

    if (candidates.length === 0) return;
    if (!params.enabled) return;
    if (now - lastChimeRef.current < MIN_CHIME_GAP_MS) return;

    lastChimeRef.current = now;
    playNeedActionChime();
  }, [params.boards, params.enabled, params.pausedBoardId]);

  return { suppress };
}
