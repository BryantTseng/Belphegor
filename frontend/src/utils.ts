import type { ActiveRun, ActivityNode, Card } from "./types";
import type { CSSProperties } from "react";

const ACTIVE_RE = /run|start|active|work|progress|queue|pending/i;
const DONE_RE = /done|complete|finish|success|fail|error|cancel|stop/i;

export function isActiveHighLevel(active: ActiveRun): boolean {
  return active === "run" || active === "audit";
}

const NEEDS_ACTION_RE = /need[s]?\s*action|flagged|blocked/i;

/** "Needs action" is a board convention: the column name is the source of truth. */
export function isNeedsActionColumn(columnName: string | null | undefined): boolean {
  return NEEDS_ACTION_RE.test(columnName ?? "");
}

function numericIndex(index: Card["index"]): number | null {
  if (typeof index === "number") return Number.isFinite(index) ? index : null;
  if (typeof index === "string" && index.trim()) {
    const parsed = Number(index);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
}

/** Compact card reference: API index when present, otherwise the id tail. */
export function cardRef(card: Pick<Card, "id" | "index">): string {
  if (typeof card.index === "string" && card.index.trim()) return card.index.trim();
  const parsed = numericIndex(card.index);
  if (parsed != null) return String(parsed);
  return card.id.slice(-6);
}

/** Stable board/card ordering used by list view. */
export function compareCardsByPosition(a: Card, b: Card): number {
  const position = (a.position ?? 0) - (b.position ?? 0);
  if (position !== 0) return position;
  const index = (numericIndex(a.index) ?? 0) - (numericIndex(b.index) ?? 0);
  if (index !== 0) return index;
  return a.title.localeCompare(b.title);
}

export function isRunLive(status: string | null | undefined, endedAt?: string | null): boolean {
  if (endedAt) return false;
  if (!status) return false;
  return ACTIVE_RE.test(status) && !DONE_RE.test(status);
}

export function isNodeLive(node: ActivityNode): boolean {
  if (node.ended_at) return false;
  const state = node.state ?? "";
  if (!state) return false;
  return ACTIVE_RE.test(state) && !DONE_RE.test(state);
}

export function isNodeSuccess(node: ActivityNode): boolean {
  return /done|complete|finish|success/i.test(node.state ?? "");
}

export function isNodeError(node: ActivityNode): boolean {
  return /fail|error|cancel/i.test(node.state ?? "");
}

export function parseTs(ts: string | null | undefined): number | null {
  if (!ts) return null;
  const parsed = Date.parse(ts);
  return Number.isFinite(parsed) ? parsed : null;
}

export function elapsedMs(
  start: string | null | undefined,
  end: string | null | undefined,
  now: number,
): number | null {
  const from = parseTs(start);
  if (from == null) return null;
  const to = parseTs(end) ?? now;
  return Math.max(0, to - from);
}

export function fmtElapsed(ms: number | null): string {
  if (ms == null) return "—";
  const total = Math.floor(ms / 1000);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (h > 0) return `${h}h ${m}m`;
  if (m > 0) return `${m}m ${s}s`;
  return `${s}s`;
}

export function fmtTokens(n: number | null | undefined): string {
  if (n == null || !Number.isFinite(n)) return "—";
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 10_000) return `${Math.round(n / 1000)}k`;
  if (n >= 1000) return `${(n / 1000).toFixed(1)}k`;
  return String(n);
}

export function totalTokens(node: ActivityNode): number {
  const t = node.tokens;
  if (!t) return 0;
  return (t.input ?? 0) + (t.output ?? 0) + (t.cache_read ?? 0) + (t.cache_write ?? 0);
}

export function fmtCost(cost: number | null | undefined): string {
  if (cost == null || !Number.isFinite(cost)) return "—";
  if (cost === 0) return "$0";
  if (cost < 0.01) return `$${cost.toFixed(4)}`;
  return `$${cost.toFixed(2)}`;
}

export function fmtBytes(bytes: number | null | undefined): string {
  if (bytes == null || !Number.isFinite(bytes)) return "";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

export function fmtTime(ts: string | null | undefined): string {
  const ms = parseTs(ts);
  if (ms == null) return "";
  return new Date(ms).toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

/** Allow only http(s) and same-origin absolute paths; everything else is dropped. */
export function safeUrl(raw: string | null | undefined): string | null {
  if (!raw) return null;
  const url = raw.trim();
  if (/^https?:\/\//i.test(url)) return url;
  if (url.startsWith("/") && !url.startsWith("//")) return url;
  return null;
}

const NAMED_COLORS: Record<string, string> = {
  "berry-red": "#e0616d",
  "pumpkin-orange": "#e58b4c",
  "lagoon-blue": "#4f9cf0",
  "pink-tulip": "#d977b8",
  "light-mud": "#a1a1aa",
  "orange-peel": "#f0a35e",
  "bright-moss": "#7ac555",
  "antique-blue": "#6d8fd1",
  "dark-granite": "#6b7280",
  "gunmetal": "#94a3b8",
  "wet-moss": "#5f9e6e",
  "midnight-blue": "#3b5b8c",
  "tiny-red": "#f87171",
  "light-concrete": "#cbd5e1",
  "sunny-yellow": "#e3c15a",
  "soft-blue": "#7dd3fc",
};

const HEX_RE = /^#[0-9a-f]{3,8}$/i;

/** Build a label chip style from an API color without trusting arbitrary CSS. */
export function labelStyle(color: string | null | undefined): CSSProperties {
  const value = (color ?? "").trim();
  let hex: string | null = null;
  if (HEX_RE.test(value)) hex = value;
  else if (value && /^[a-z-]+$/i.test(value)) hex = NAMED_COLORS[value.toLowerCase()] ?? null;
  if (!hex) return {};
  return {
    borderColor: hex,
    backgroundColor: `${hex}26`,
    color: hex,
  };
}

export function setCardHash(cardId: string | null): void {
  if (cardId) {
    window.location.hash = `card=${encodeURIComponent(cardId)}`;
    return;
  }
  const { pathname, search } = window.location;
  window.history.replaceState(null, "", `${pathname}${search}`);
  window.dispatchEvent(new PopStateEvent("popstate"));
}

export function readCardHash(): string | null {
  const raw = window.location.hash.replace(/^#/, "");
  if (!raw) return null;
  const params = new URLSearchParams(raw);
  const cardId = params.get("card");
  return cardId ? cardId : null;
}

export function readBoardPref(): string | null {
  try {
    return window.localStorage.getItem("kb.kanban.board");
  } catch {
    return null;
  }
}

export function writeBoardPref(boardId: string): void {
  try {
    window.localStorage.setItem("kb.kanban.board", boardId);
  } catch {
    // ignore storage failures (private mode)
  }
}
