import type { ActiveRun, ActivityNode, Card, Run, TranscriptEntry } from "./types";
import type { CSSProperties } from "react";

const ACTIVE_RE = /run|start|active|work|progress|queue|pending/i;
const DONE_RE = /done|complete|finish|success|fail|error|cancel|stop/i;

export function isActiveHighLevel(active: ActiveRun): boolean {
  return active === "run" || active === "plan" || active === "audit";
}

/** A run is waiting for a free slot: visible, but not actually executing. */
export function isQueued(active: ActiveRun): boolean {
  return active === "queued";
}

/**
 * UI-only liveness: a card is "live" when a run is executing or queued. Deliberately
 * separate from `isActiveHighLevel`, which drives counts, the sidebar dot, the
 * "Running" facet, spinners and poll cadence and must stay running-only.
 */
export function isCardLive(active: ActiveRun): boolean {
  return isActiveHighLevel(active) || isQueued(active);
}

/** Human label + tooltip for a live run kind (spinner-only badges ignore `text`). */
export function activeFlagLabel(active: ActiveRun): { title: string; text: string } {
  if (active === "audit") return { title: "Auditing", text: "auditing" };
  if (active === "plan") return { title: "Planning", text: "planning" };
  if (active === "queued") return { title: "Queued", text: "queued" };
  return { title: "Running", text: "running" };
}

const NEEDS_ACTION_RE = /need[s]?\s*action|flagged|blocked/i;

/** "Needs action" is a board convention: the column name is the source of truth. */
export function isNeedsActionColumn(columnName: string | null | undefined): boolean {
  return NEEDS_ACTION_RE.test(columnName ?? "");
}

/** Minimal board shape the sidebar needs to count cards awaiting action. */
export interface BoardNeedsSource {
  id: string;
  cards: ReadonlyArray<Pick<Card, "list_name">>;
}

/** Count cards sitting in a "needs action" column. */
export function needsActionCount(cards: ReadonlyArray<Pick<Card, "list_name">>): number {
  let total = 0;
  for (const card of cards) {
    if (isNeedsActionColumn(card.list_name)) total += 1;
  }
  return total;
}

/** Per-board needs-action counts; boards with none are omitted. */
export function buildNeedsByBoard(
  boards: ReadonlyArray<BoardNeedsSource | null | undefined>,
): Map<string, number> {
  const needs = new Map<string, number>();
  for (const board of boards) {
    if (!board) continue;
    const count = needsActionCount(board.cards);
    if (count > 0) needs.set(board.id, count);
  }
  return needs;
}

const BACKLOG_RE = /backlog/i;

/** "Backlog" is a board convention: the column name is the source of truth. */
export function isBacklogColumn(columnName: string | null | undefined): boolean {
  return BACKLOG_RE.test(columnName ?? "");
}

/** Minimal board shape the sidebar needs to count open cards. */
export interface BoardOpenSource {
  id: string;
  cards: ReadonlyArray<Pick<Card, "done" | "list_name">>;
}

/**
 * Count open cards: not done and not parked in a Backlog column.
 * `done` is optional on `Card`, so `undefined` counts as not done.
 */
export function openCardCount(
  cards: ReadonlyArray<Pick<Card, "done" | "list_name">>,
): number {
  let total = 0;
  for (const card of cards) {
    if (card.done) continue;
    if (isBacklogColumn(card.list_name)) continue;
    total += 1;
  }
  return total;
}

/** Per-board open counts; boards with none are omitted. */
export function buildOpenByBoard(
  boards: ReadonlyArray<BoardOpenSource | null | undefined>,
): Map<string, number> {
  const open = new Map<string, number>();
  for (const board of boards) {
    if (!board) continue;
    const count = openCardCount(board.cards);
    if (count > 0) open.set(board.id, count);
  }
  return open;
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

/** Run fields that decide whether a turn can still be running. */
export interface RunLiveFields {
  status?: string | null;
  ended_at?: string | null;
  /** Cancelled by Interrupt/Stop; a cancelled turn is never live. */
  interrupted?: boolean;
  /** `steer` or `stop`; any non-empty reason means the turn was cancelled. */
  interrupt_reason?: string | null;
  /** Unfinished run past the timeout; must never look live. */
  stalled?: boolean;
}

const CANCEL_RE = /cancel|stopped?\b|interrupt|abort|kill/i;
const ERROR_RE = /fail|error|crash|timeout|broken/i;
const OK_RE = /done|complete|finish|success/i;
const NEEDS_RE = /need|input|action|wait|review|question|ask|blocked/i;

/** True when the turn was cancelled by the user (or the backend says so). */
export function isRunInterrupted(run: RunLiveFields): boolean {
  if (run.interrupted) return true;
  if ((run.interrupt_reason ?? "").trim()) return true;
  return CANCEL_RE.test(run.status ?? "");
}

export function isRunLive(run: RunLiveFields): boolean {
  if (run.ended_at) return false;
  if (run.stalled || isRunInterrupted(run)) return false;
  const status = run.status;
  if (!status) return false;
  return ACTIVE_RE.test(status) && !DONE_RE.test(status);
}

/** Dot/text tone for one run row, distinguishing ended states from live ones. */
export type RunTone = "live" | "cancelled" | "stalled" | "ok" | "needs" | "error" | "idle";

/**
 * Derive a run's display tone. A run is only `live` while it is genuinely
 * executing: ended runs are never live, and neither are cancelled or stalled
 * turns (the backend may leave their status looking active). Every other status
 * maps to a distinct terminal/non-live tone so two rows can never both read as
 * the pulsing green "live" dot.
 */
export function runTone(run: RunLiveFields): RunTone {
  if (isRunInterrupted(run)) return "cancelled";
  if (run.stalled) return "stalled";
  if (isRunLive(run)) return "live";
  const status = (run.status ?? "").trim();
  if (status) {
    if (ERROR_RE.test(status)) return "error";
    if (OK_RE.test(status)) return "ok";
    if (NEEDS_RE.test(status)) return "needs";
  }
  // An ended run with an unrecognized status still finished: paint it done so
  // it can never sit next to a genuinely running turn as a second live dot.
  if (run.ended_at) return "ok";
  return "idle";
}

export function isNodeLive(node: ActivityNode): boolean {
  if (node.ended_at) return false;
  const state = node.state ?? "";
  if (!state) return false;
  return ACTIVE_RE.test(state) && !DONE_RE.test(state);
}

/** One resolved drawer status shared by the header pill, properties row and Details tab. */
export type CardStatusKind = "run" | "plan" | "audit" | "queued" | null;
export type CardStatusTone = "live" | "queued" | "ok" | "idle" | "needs";

export interface CardStatus {
  kind: CardStatusKind;
  title: string;
  tone: CardStatusTone;
}

/** Fields of a run that decide live vs. queued. */
type StatusRun = Pick<
  Run,
  "kind" | "status" | "ended_at" | "interrupted" | "interrupt_reason" | "stalled"
>;

function normalized(value: string | null | undefined): string {
  return (value ?? "").trim().toLowerCase();
}

/**
 * A run waiting for a slot. `isRunLive` alone would call "queued" live (the
 * ACTIVE_RE matches `queue`), so queued runs must be excluded from the live
 * fallback and reported separately.
 */
export function isQueuedRun(run: Pick<StatusRun, "kind" | "status">): boolean {
  return normalized(run.kind) === "queued" || normalized(run.status) === "queued";
}

function liveKind(active: ActiveRun | null | undefined): "run" | "plan" | "audit" | null {
  if (active === "plan" || active === "audit" || active === "run") return active;
  return null;
}

/** Run kind → status kind. Unknown/implementation kinds count as a plain run. */
function kindFromRun(run: Pick<StatusRun, "kind">): "run" | "plan" | "audit" {
  const kind = normalized(run.kind);
  if (kind === "plan" || kind === "planning") return "plan";
  if (kind === "audit" || kind === "auditing") return "audit";
  return "run";
}

function liveStatus(kind: "run" | "plan" | "audit"): CardStatus {
  // activeFlagLabel is only safe for real live kinds: it maps null to "Running".
  return { kind, title: activeFlagLabel(kind).title, tone: "live" };
}

export interface CardStatusInput {
  card?: Pick<Card, "active" | "done"> | null;
  /** The open card's flag from the faster board poll. */
  boardActive?: ActiveRun | null;
  /** Card-query runs (queued marker) plus activity runs, when available. */
  runs?: ReadonlyArray<StatusRun>;
  nodes?: ReadonlyArray<ActivityNode>;
  /** Newest journaled run status; a NEEDS_INPUT run asks for user input. */
  lastRunStatus?: string | null;
}

/** Activity data the drawer may use for the status. */
export interface StatusActivityInput {
  runs: ReadonlyArray<StatusRun>;
  nodes: ReadonlyArray<ActivityNode>;
}

/**
 * Gate cached activity data behind the Agents tab. The activity query is only
 * enabled there, but TanStack keeps its cache for ~5 minutes; after a run ends,
 * reopening the drawer on another tab must not resurrect a live badge from that
 * cache. Card-query runs are passed to the resolver separately and stay
 * authoritative.
 */
export function statusActivityInput(
  tab: string | null | undefined,
  runs: ReadonlyArray<StatusRun> | null | undefined,
  nodes: ReadonlyArray<ActivityNode> | null | undefined,
): StatusActivityInput {
  if (tab !== "agents") return { runs: [], nodes: [] };
  return { runs: runs ?? [], nodes: nodes ?? [] };
}

/**
 * Resolve the one status every drawer surface displays.
 *
 * Priority: the card's own live `active` flag (which intentionally outranks
 * `done`, so a live run on a Done card still reads live), then a finished card,
 * then the fresh board flag, then live runs, then queued (the card/board flag or
 * a queued run), then live nodes. With nothing live, a queued card wins over
 * plain idle. When everything is settled, a newest run that ended NEEDS_INPUT
 * reports "Needs input" (`needs`); only an unrecognized/DONE history reads
 * plain Idle. `card.done` deliberately beats the board, activity and needs
 * fallbacks so a finished card never inherits a stale live flag.
 */
export function resolveCardStatus({
  card,
  boardActive,
  runs,
  nodes,
  lastRunStatus,
}: CardStatusInput): CardStatus {
  // A run still going on a card already in Done must keep showing live.
  const direct = liveKind(card?.active ?? null);
  if (direct) return liveStatus(direct);

  if (card?.done) return { kind: null, title: "Done", tone: "ok" };

  const fromBoard = liveKind(boardActive ?? null);
  if (fromBoard) return liveStatus(fromBoard);

  const liveRun = (runs ?? []).find(
    (run) => !isQueuedRun(run) && isRunLive(run),
  );
  if (liveRun) return liveStatus(kindFromRun(liveRun));

  // Queued cards never coexist with a real live node, so a stale live node must
  // not mask a waiting card. The backend stamps `active:"queued"` from
  // `jobs.queued_ids()`; the card-query runs carry the same marker.
  if (
    card?.active === "queued" ||
    boardActive === "queued" ||
    (runs ?? []).some(isQueuedRun)
  ) {
    return { kind: "queued", title: "Queued", tone: "queued" };
  }
  if ((nodes ?? []).some(isNodeLive)) return liveStatus("run");

  // Nothing is live or queued: a newest run that ended NEEDS_INPUT is still
  // waiting on the user, so it must not be flattened into Idle.
  if (NEEDS_RE.test((lastRunStatus ?? "").trim())) {
    return { kind: null, title: "Needs input", tone: "needs" };
  }

  return { kind: null, title: "Idle", tone: "idle" };
}

/** Deliveries a run-interrupt request can report back. */
export type InterruptDelivery = "interrupted" | "queued" | "stopped";

/**
 * Interrupt/Stop controls only exist while a run turn is live. Audits are
 * deliberately excluded: they never read the cancel flag and their processes
 * are not tagged per card, so the bridge cannot interrupt one. The resolved
 * status tone is the one value every drawer surface already renders, so it is
 * also the gate for both controls (a queued card has no running turn to stop).
 */
export function canInterrupt(
  status: Pick<CardStatus, "tone" | "kind"> | null | undefined,
): boolean {
  return status?.tone === "live" && status.kind !== "audit";
}

const INTERRUPT_TOASTS: Record<InterruptDelivery, string> = {
  interrupted: "Interrupted — your message is now driving the turn",
  queued: "Queued — it will start as soon as the card is free",
  stopped: "Stopped — card moved to Need Action",
};

/** Toast copy for a run-interrupt delivery; pure, so it stays unit-testable. */
export function interruptToast(delivery: InterruptDelivery): string {
  return INTERRUPT_TOASTS[delivery] ?? INTERRUPT_TOASTS.stopped;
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

/** Compact relative timestamp for comment headers ("just now", "5m ago", …). */
export function fmtRelative(ts: string | null | undefined, now: number = Date.now()): string {
  const ms = parseTs(ts);
  if (ms == null) return "";
  const seconds = Math.floor(Math.max(0, now - ms) / 1000);
  if (seconds < 60) return "just now";
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.floor(hours / 24);
  if (days < 7) return `${days}d ago`;
  const date = new Date(ms);
  const sameYear = date.getFullYear() === new Date(now).getFullYear();
  return date.toLocaleDateString(
    [],
    sameYear
      ? { month: "short", day: "numeric" }
      : { year: "numeric", month: "short", day: "numeric" },
  );
}

/**
 * Who wrote a comment. Agents win over the resolved self flag: in single-key mode
 * the bot posts as the admin account, so `is_self` and `is_bot` can both be true.
 * A resolved self flag decides humans; legacy responses default non-bots to "You".
 */
export function commentRole(comment: {
  is_bot?: boolean;
  is_self?: boolean | null;
}): { isSelf: boolean; isAgent: boolean; label: string } {
  const isAgent = Boolean(comment.is_bot);
  const isSelf = !isAgent && (comment.is_self ?? true);
  return { isSelf, isAgent, label: isAgent ? "Agent" : isSelf ? "You" : "Human" };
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

/** Scroll metrics accepted by `isAtScrollBottom` (element or a plain object). */
export interface ScrollMetrics {
  scrollHeight: number;
  scrollTop: number;
  clientHeight: number;
}

/**
 * True when the scroll container is within `threshold` px of its bottom.
 * Overscroll (scrollTop past the maximum) counts as at-bottom too.
 */
export function isAtScrollBottom(el: ScrollMetrics, threshold = 64): boolean {
  return el.scrollHeight - el.scrollTop - el.clientHeight < threshold;
}

/**
 * Stable identity for a transcript entry. Streamed entries expose a `key` that
 * survives text growth and seq renumbering; older payloads fall back to `seq`.
 */
export function transcriptEntryKey(entry: TranscriptEntry): string {
  const key = typeof entry.key === "string" ? entry.key.trim() : "";
  return key ? `k:${key}` : `s:${entry.seq}`;
}

/**
 * True while an entry is still being written. Explicit `done`/`live` flags win;
 * older payloads fall back to the parent node's liveness.
 */
export function isStreamingEntry(entry: TranscriptEntry, nodeLive: boolean): boolean {
  if (entry.done) return false;
  if (typeof entry.live === "boolean") return entry.live;
  return nodeLive;
}

function sameTranscriptEntry(a: TranscriptEntry, b: TranscriptEntry): boolean {
  return (
    a === b ||
    (a.seq === b.seq &&
      a.key === b.key &&
      a.text === b.text &&
      a.summary === b.summary &&
      a.status === b.status &&
      a.tool === b.tool &&
      a.role === b.role &&
      a.kind === b.kind &&
      a.ts === b.ts &&
      a.done === b.done &&
      a.live === b.live)
  );
}

function sortBySeq(entries: TranscriptEntry[]): TranscriptEntry[] {
  return [...entries].sort((a, b) => a.seq - b.seq);
}

/**
 * Immutable single-entry upsert used by the SSE handler. Matching prefers a
 * streamed `key` (so a growing text part is replaced in place); otherwise it
 * falls back to the historical `seq` identity. Returns the SAME array
 * reference when the entry is unchanged.
 */
export function upsertEntry(
  entries: TranscriptEntry[],
  entry: TranscriptEntry,
): TranscriptEntry[] {
  const key = typeof entry.key === "string" ? entry.key.trim() : "";
  if (key) {
    const index = entries.findIndex(
      (existing) => typeof existing.key === "string" && existing.key.trim() === key,
    );
    if (index >= 0) {
      const existing = entries[index];
      if (!existing || sameTranscriptEntry(existing, entry)) return entries;
      const next = entries.slice();
      next[index] = entry;
      // A re-keyed row whose seq moved must stay ordered by seq.
      return existing.seq === entry.seq ? next : sortBySeq(next);
    }
  }
  const seqIndex = entries.findIndex((existing) => existing.seq === entry.seq);
  if (seqIndex >= 0) {
    const existing = entries[seqIndex];
    if (!existing) return entries;
    // Two different streamed names sharing a seq are distinct entries, not a
    // rewrite of one another; insert the newcomer into seq order.
    if (
      key &&
      typeof existing.key === "string" &&
      existing.key.trim() !== key
    ) {
      return sortBySeq([...entries, entry]);
    }
    if (sameTranscriptEntry(existing, entry)) return entries;
    const next = entries.slice();
    next[seqIndex] = entry;
    return next;
  }
  return sortBySeq([...entries, entry]);
}

/**
 * Merge incremental transcript entries, overwriting existing rows in place
 * (OpenCode streams parts in place). Returns the SAME array reference when
 * nothing changed, and an ascending-by-seq array otherwise.
 */
export function mergeTranscriptEntries(
  previous: TranscriptEntry[],
  incoming: TranscriptEntry[],
): TranscriptEntry[] {
  if (incoming.length === 0) return previous;
  let merged = previous;
  for (const entry of incoming) merged = upsertEntry(merged, entry);
  return merged;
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

// Mirrors the board provider's SESSION_TAG_RE: a provider session footer is
// only metadata when it sits at the very end of the description. `agy` stays in
// the alternation so legacy agy-era card footers are still stripped.
const SESSION_TAG_RE =
  /\n*<!--\s*(?:agy|claude|opencode|kanban)-session:[A-Za-z0-9._-]+\s*-->\s*$/;

const FENCED_CODE_RE = /^```[^\n]*\n?([\s\S]*?)^```[ \t]*$/gm;
const INLINE_CODE_RE = /`+([^`\n]*)`+/g;
// Emphasis only at word boundaries: the delimiters may not touch a word
// character, another `*`, or a slash (so `src/**/*.ts` survives intact). The
// inner text must be non-empty, must not start or end with whitespace, and must
// not contain another `*`.
const BOLD_RE = /(?<![\w*/])\*\*(?![\s*])([^\s*](?:[^*]*[^\s*])?)\*\*(?![\w*/])/g;
const ITALIC_RE = /(?<![\w*/])\*(?![\s*])([^\s*](?:[^*]*[^\s*])?)\*(?![\w*/])/g;

/**
 * Temporarily swap every code region for an opaque token so the Markdown
 * flattening below can never touch identifiers or emphasis characters inside
 * code. The fence lines and backticks are dropped; the body is kept verbatim.
 */
function protectCode(text: string): { text: string; restore: (value: string) => string } {
  const stored: string[] = [];
  const stash = (body: string): string => {
    const token = `\u0000kbcode${stored.length}\u0000`;
    stored.push(body);
    return token;
  };
  let protectedText = text.replace(FENCED_CODE_RE, (_match, body: string) => stash(body));
  // Unclosed fences still lose their marker line; the body stays inline.
  protectedText = protectedText.replace(/^```.*$/gm, "");
  protectedText = protectedText.replace(INLINE_CODE_RE, (_match, body: string) => stash(body));
  const restore = (value: string): string => {
    let restored = value;
    for (let index = 0; index < stored.length; index += 1) {
      restored = restored.replace(`\u0000kbcode${index}\u0000`, () => stored[index]);
    }
    return restored;
  };
  return { text: protectedText, restore };
}

// Attachment markup the uploader writes: an inline image (`inline=1`) or a
// download link. Both are removed from the card face so filenames never leak;
// the tile shows an attachment badge instead.
const ATTACHMENT_IMAGE_MD_RE = /!\[[^\]]*\]\(\/api\/kanban\/attachment\?[^)]*\)/g;
const ATTACHMENT_LINK_MD_RE = /\[[^\]]*\]\(\/api\/kanban\/attachment\?[^)]*\)/g;
// Any `/api/kanban/attachment?id=<id>` URL, with or without `&inline=1`.
const ATTACHMENT_ID_RE = /\/api\/kanban\/attachment\?id=([^&)\s"'<>]+)/g;

/**
 * Count the distinct attachments a description references, so a tile can show
 * a count badge without rendering filenames. Ids stay percent-encoded on
 * purpose: two spellings of the same id are two distinct strings here.
 */
export function cardAttachmentCount(raw: string | null | undefined): number {
  if (!raw) return 0;
  const text = raw.replace(/\r\n?/g, "\n");
  if (!text.trim()) return 0;
  // Ignore attachment URLs inside fenced/inline code, matching the card face:
  // protectCode swaps code bodies for opaque tokens before we scan for ids.
  const ids = new Set<string>();
  for (const match of protectCode(text).text.matchAll(ATTACHMENT_ID_RE)) {
    const id = match[1];
    if (id) ids.add(id);
  }
  return ids.size;
}

/**
 * Flatten a card's Markdown description into the plain text shown on a tile.
 * Strips hidden session tags and light Markdown syntax so the card face reads
 * naturally, while leaving code, identifiers, paths, URLs and globs verbatim.
 * Attachment markup is dropped entirely (never its filename).
 * Returns "" for missing/blank descriptions.
 */
export function cardDescriptionText(raw: string | null | undefined): string {
  if (!raw) return "";
  let text = raw.replace(/\r\n?/g, "\n").trim();
  if (!text) return "";
  // Hidden provider session metadata usually arrives stripped by the API, but
  // never leak it onto the card face when it slips through.
  text = text.replace(SESSION_TAG_RE, "");
  const code = protectCode(text);
  text = code.text;
  // Attachment images and links vanish before the generic passes below, which
  // would otherwise leave their alt text / label (the filename) behind.
  text = text.replace(ATTACHMENT_IMAGE_MD_RE, "");
  text = text.replace(ATTACHMENT_LINK_MD_RE, "");
  // Removing an attachment can strand spaces and blank lines; tidy them up.
  text = text.replace(/[ \t]+$/gm, "");
  text = text.replace(/\n{3,}/g, "\n\n");
  text = text.trim();
  // Images resolve to their alt text (or disappear when there is none).
  text = text.replace(/!\[([^\]]*)\]\([^)]*\)/g, "$1");
  // Links resolve to their label.
  text = text.replace(/\[([^\]]*)\]\([^)]*\)/g, "$1");
  // Heading markers at the start of a line.
  text = text.replace(/^[ \t]{0,3}#{1,6}[ \t]+/gm, "");
  // Blockquote markers.
  text = text.replace(/^[ \t]{0,3}>[ \t]?/gm, "");
  // Unordered and ordered list markers.
  text = text.replace(/^[ \t]*[-*+][ \t]+/gm, "");
  text = text.replace(/^[ \t]*\d+[.)][ \t]+/gm, "");
  // Bold/italic emphasis markers (underscore emphasis is intentionally not
  // handled: `snake_case` and `__init__` must survive).
  text = text.replace(BOLD_RE, "$1");
  text = text.replace(ITALIC_RE, "$1");
  // Collapse runs of blank lines and trim the edges.
  text = text.replace(/\n{3,}/g, "\n\n");
  text = code.restore(text);
  return text.trim();
}

/** Allow only http(s) and same-origin absolute paths; everything else is dropped. */
export function safeUrl(raw: string | null | undefined): string | null {
  if (!raw) return null;
  const url = raw.trim();
  if (/^https?:\/\//i.test(url)) return url;
  if (url.startsWith("/") && !url.startsWith("//")) return url;
  return null;
}

/**
 * Thumbnail URL for an attachment: like `safeUrl`, but appends `inline=1` so
 * the backend streams the image instead of forcing a download. URLs that
 * already carry an `inline` param are left untouched; unsafe URLs return null.
 */
export function attachmentThumbUrl(raw: string | null | undefined): string | null {
  const url = safeUrl(raw);
  if (!url) return null;
  const hashIndex = url.indexOf("#");
  const base = hashIndex >= 0 ? url.slice(0, hashIndex) : url;
  const hash = hashIndex >= 0 ? url.slice(hashIndex) : "";
  const origin =
    typeof window !== "undefined" && window.location?.origin
      ? window.location.origin
      : "http://localhost";
  let parsed: URL;
  try {
    parsed = new URL(base, origin);
  } catch {
    return null;
  }
  if (parsed.searchParams.has("inline")) return url;
  const separator = base.includes("?") ? "&" : "?";
  return `${base}${separator}inline=1${hash}`;
}

/** The attachment fields needed to build Markdown for an upload. */
export interface AttachmentMarkdownInput {
  id: string;
  name: string;
  is_image: boolean;
}

/**
 * Markdown that links a freshly uploaded attachment. Images render inline via
 * `inline=1`; everything else links to the download endpoint.
 */
export function uploadMarkdown(attachment: AttachmentMarkdownInput): string {
  // Markdown labels can't escape brackets reliably; flatten them instead.
  const name = attachment.name.replace(/[[\]]/g, "_").trim() || "attachment";
  const id = encodeURIComponent(attachment.id);
  return attachment.is_image
    ? `![${name}](/api/kanban/attachment?id=${id}&inline=1)`
    : `[${name}](/api/kanban/attachment?id=${id})`;
}

/**
 * Files offered by a paste or drop. `files` is the fast path; some browsers
 * only populate `items` (e.g. a screenshot copied from an app), so fall back
 * to file-kind items when the list is empty.
 */
export function collectClipboardFiles(clipboard: DataTransfer | null): File[] {
  if (!clipboard) return [];
  const files = Array.from(clipboard.files ?? []);
  if (files.length > 0) return files;
  for (const item of Array.from(clipboard.items ?? [])) {
    if (item.kind !== "file") continue;
    const file = item.getAsFile();
    if (file) files.push(file);
  }
  return files;
}

/** Drag events only carry the `Files` type when the OS is dragging files. */
export function isFileDrag(types: readonly string[] | undefined): boolean {
  return Array.from(types ?? []).includes("Files");
}

/** True for Ctrl+Enter or Cmd+Enter (submit shortcut). */
export function isModEnter(event: Pick<KeyboardEvent, "key" | "ctrlKey" | "metaKey">): boolean {
  return event.key === "Enter" && (event.ctrlKey || event.metaKey);
}

/**
 * Insert `markdown` over `[start, end)`, padding with newlines when the
 * adjoining text lacks one so uploaded blocks stay on their own lines. Returns
 * the new value plus the caret position just after the inserted text.
 */
export function insertMarkdownAt(
  value: string,
  markdown: string,
  start: number,
  end: number = start,
): { value: string; caret: number } {
  const before = value.slice(0, start);
  const after = value.slice(end);
  const lead = before.length > 0 && !before.endsWith("\n") ? "\n" : "";
  const trail = after.length > 0 && !after.startsWith("\n") ? "\n" : "";
  const insert = `${lead}${markdown}${trail}`;
  return { value: `${before}${insert}${after}`, caret: before.length + insert.length };
}

const IMAGE_EXT_RE = /\.(?:png|jpe?g|gif|webp|avif)$/i;

/** How an attachment can be shown inline in the board. */
export type AttachmentKind = "image" | "video" | "audio" | "pdf" | "html" | "text" | "file";

const KIND_BY_EXT: Array<[RegExp, AttachmentKind]> = [
  [/\.(?:png|jpe?g|gif|webp|avif|svg)$/i, "image"],
  [/\.(?:mp4|m4v|webm|mov)$/i, "video"],
  [/\.(?:mp3|m4a|ogg|oga|wav)$/i, "audio"],
  [/\.pdf$/i, "pdf"],
  [/\.x?html?$/i, "html"],
  [/\.(?:txt|md|markdown|csv|tsv|json|ya?ml|log|toml)$/i, "text"],
];

/**
 * The inline preview an attachment gets: by its served MIME type, then its
 * file extension. A generic `application/octet-stream` says nothing, so the
 * name decides (or it stays a plain `file` link).
 */
export function attachmentKind(file: {
  name?: string | null;
  mime?: string | null;
  is_image?: boolean | null;
}): AttachmentKind {
  const mime = (file.mime ?? "").split(";")[0].trim().toLowerCase();
  if (file.is_image || mime.startsWith("image/")) return "image";
  if (mime.startsWith("video/")) return "video";
  if (mime.startsWith("audio/")) return "audio";
  if (mime === "application/pdf") return "pdf";
  if (mime === "text/html" || mime === "application/xhtml+xml") return "html";
  if (mime.startsWith("text/") || mime === "application/json") return "text";
  const name = (file.name ?? "").trim();
  for (const [re, kind] of KIND_BY_EXT) if (re.test(name)) return kind;
  return "file";
}

/** The forced-download URL for an attachment link (`download=1`). */
export function attachmentDownloadUrl(raw: string | null | undefined): string | null {
  const url = safeUrl(raw);
  if (!url) return null;
  return `${url}${url.includes("?") ? "&" : "?"}download=1`;
}

/**
 * Whether an attachment can be previewed as a raster image. SVG is excluded
 * on purpose: the backend serves it as a download, so it is not thumbnailable.
 */
export function isImageAttachment(file: {
  name?: string | null;
  is_image?: boolean | null;
}): boolean {
  if (file.is_image) return true;
  return IMAGE_EXT_RE.test((file.name ?? "").trim());
}

/**
 * Recognize a standalone `/report?...` link and return its comment id.
 *
 * Report links in comments may be relative (`/report?t=…&c=…&s=…`) or
 * absolute against the configured public host. Anything else (other paths,
 * other schemes, non-http hosts) is rejected so the drawer never intercepts
 * ordinary links.
 */
export function reportLinkTarget(
  rawHref: string | null | undefined,
): { commentId: string | null } | null {
  if (!rawHref) return null;
  const base =
    typeof window !== "undefined" && window.location?.origin
      ? window.location.origin
      : "http://localhost";
  let url: URL;
  try {
    url = new URL(rawHref, base);
  } catch {
    return null;
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") return null;
  if (url.pathname !== "/report") return null;
  const commentId = url.searchParams.get("c");
  return { commentId: commentId && commentId.trim() ? commentId : null };
}

/**
 * A signed /access or /proceed link intercepted inside a comment.
 */
export type ApprovalLink =
  | {
      kind: "access";
      cardId: string;
      commentId: string;
      action: "approve" | "deny";
      items: string[];
    }
  | { kind: "proceed"; cardId: string; commentId: string };

/**
 * Recognize a standalone `/access?...` or `/proceed?...` link so the drawer can
 * approve access or resume a plan without opening a new tab. Mirrors
 * `reportLinkTarget`: relative or absolute http(s) links are accepted on any
 * host (the bridge may sign against `BELPHEGOR_PUBLIC_URL`); anything else is rejected.
 *
 * Query params come from the backend's signed links:
 * - `/access?t=<card>&c=<comment>&a=approve|deny&i=<item,item>&s=<sig>`
 * - `/proceed?t=<card>&c=<comment>&s=<sig>`
 */
export function approvalLinkTarget(rawHref: string | null | undefined): ApprovalLink | null {
  if (!rawHref) return null;
  const base =
    typeof window !== "undefined" && window.location?.origin
      ? window.location.origin
      : "http://localhost";
  let url: URL;
  try {
    url = new URL(rawHref, base);
  } catch {
    return null;
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") return null;

  const cardId = (url.searchParams.get("t") ?? "").trim();
  const commentId = (url.searchParams.get("c") ?? "").trim();
  if (!cardId || !commentId) return null;

  if (url.pathname === "/proceed") {
    return { kind: "proceed", cardId, commentId };
  }
  if (url.pathname !== "/access") return null;

  const action = (url.searchParams.get("a") ?? "").trim().toLowerCase();
  if (action !== "approve" && action !== "deny") return null;
  const items = (url.searchParams.get("i") ?? "")
    .split(",")
    .map((item) => item.trim())
    .filter(Boolean);
  return { kind: "access", cardId, commentId, action, items };
}

/**
 * Canonical board label palette (all 42 named colors; originally imported from
 * Planka v2 so existing labels keep rendering).
 * Keys are matched case-insensitively; values are lowercase `#rrggbb`.
 * `silver-glint` and `pirate-gold` are solid stand-ins for the original gradients.
 */
export const BOARD_LABEL_COLORS: Record<string, string> = {
  "muddy-grey": "#69655a",
  "autumn-leafs": "#c9b037",
  "morning-sky": "#52b9d5",
  "antique-blue": "#6c99bb",
  "egg-yellow": "#f9c423",
  "desert-sand": "#fad371",
  "dark-granite": "#8b8680",
  "fresh-salad": "#ced85e",
  "lagoon-blue": "#109dc0",
  "midnight-blue": "#0a63a0",
  "light-orange": "#fdae5f",
  "pumpkin-orange": "#ed9223",
  "light-concrete": "#afb0a4",
  "sunny-grass": "#beca02",
  "navy-blue": "#1d7299",
  "lilac-eyes": "#406cbd",
  "apricot-red": "#fc736c",
  "orange-peel": "#de692f",
  "silver-glint": "#a9a9a9",
  "bright-moss": "#96b352",
  "deep-ocean": "#004c70",
  "summer-sky": "#5d9cec",
  "berry-red": "#e83855",
  "light-cocoa": "#a85540",
  "grey-stone": "#aab2bd",
  "tank-green": "#8aa177",
  "coral-green": "#2b6a6c",
  "sugar-plum": "#7e86c7",
  "pink-tulip": "#e34f7c",
  "shady-rust": "#87564a",
  "wet-rock": "#83949b",
  "wet-moss": "#4a8753",
  "turquoise-sea": "#00858a",
  "lavender-fields": "#b287bd",
  "piggy-red": "#f97394",
  "light-mud": "#c7a57a",
  "gun-metal": "#4f6573",
  "modern-green": "#77ce87",
  "french-coast": "#00b4b1",
  "sweet-lilac": "#975298",
  "red-burgundy": "#ad5f7d",
  "pirate-gold": "#c08a12",
  // Legacy aliases kept for boards created with the old 16-color table.
  "gunmetal": "#4f6573",
  "tiny-red": "#f87171",
  "sunny-yellow": "#f9c423",
  "soft-blue": "#7dd3fc",
};

/** Accept `#rgb`, `#rrggbb` and `#rrggbbaa`; reject everything else. */
const HEX_RE = /^#(?:[0-9a-f]{3}|[0-9a-f]{6}|[0-9a-f]{8})$/i;

/**
 * Accept bare `rgb`, `rrggbb` and `rrggbbaa` (no leading `#`), which is how the
 * SQLite board stores label colors.
 */
const BARE_HEX_RE = /^(?:[0-9a-f]{3}|[0-9a-f]{6}|[0-9a-f]{8})$/i;

export const CARD_BG_LIGHT: readonly [number, number, number] = [0xd8, 0xd1, 0xc3];
export const CARD_BG_DARK: readonly [number, number, number] = [0x32, 0x2d, 0x27];
/** @deprecated Use CARD_BG_LIGHT / CARD_BG_DARK (kept for older callers). */
export const CARD_BG = CARD_BG_DARK;
const LABEL_TINT_ALPHA = 0.28;
const MIN_CONTRAST = 4.5;

export type ColorScheme = "light" | "dark";

/**
 * Active board color scheme. An explicit `data-theme` on <html> wins, then the
 * OS preference, then dark (the historical default and the SSR/node default).
 */
export function currentScheme(): ColorScheme {
  if (typeof document !== "undefined") {
    const theme = document.documentElement?.dataset?.theme;
    if (theme === "light" || theme === "dark") return theme;
  }
  if (typeof window !== "undefined" && typeof window.matchMedia === "function") {
    try {
      return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
    } catch {
      // Fall through to the historical default when matchMedia is unusable.
    }
  }
  return "dark";
}

function normalizeHex(value: string): string | null {
  if (!HEX_RE.test(value)) return null;
  const raw = value.slice(1).toLowerCase();
  if (raw.length === 3) {
    return `#${raw[0]}${raw[0]}${raw[1]}${raw[1]}${raw[2]}${raw[2]}`;
  }
  if (raw.length === 8) return `#${raw.slice(0, 6)}`;
  return `#${raw}`;
}

/**
 * Resolve a board label palette name or a hex color (with or without a leading
 * `#`) to a safe lowercase `#rrggbb`.
 */
export function labelColorHex(color: string | null | undefined): string | null {
  const value = (color ?? "").trim();
  if (!value) return null;
  const hex = normalizeHex(value);
  if (hex) return hex;
  if (BARE_HEX_RE.test(value)) {
    const bare = normalizeHex(`#${value}`);
    if (bare) return bare;
  }
  return BOARD_LABEL_COLORS[value.toLowerCase()] ?? null;
}

function hexToRgb(hex: string): [number, number, number] {
  return [
    Number.parseInt(hex.slice(1, 3), 16),
    Number.parseInt(hex.slice(3, 5), 16),
    Number.parseInt(hex.slice(5, 7), 16),
  ];
}

function channelLuminance(value: number): number {
  const srgb = value / 255;
  return srgb <= 0.04045 ? srgb / 12.92 : ((srgb + 0.055) / 1.055) ** 2.4;
}

function relativeLuminance([r, g, b]: readonly [number, number, number]): number {
  return (
    0.2126 * channelLuminance(r) +
    0.7152 * channelLuminance(g) +
    0.0722 * channelLuminance(b)
  );
}

function contrastRatio(
  foreground: readonly [number, number, number],
  background: readonly [number, number, number],
): number {
  const a = relativeLuminance(foreground);
  const b = relativeLuminance(background);
  const [hi, lo] = a >= b ? [a, b] : [b, a];
  return (hi + 0.05) / (lo + 0.05);
}

/** The visible chip background: 28% label hex over the active card surface. */
function tintedBackground(
  rgb: readonly [number, number, number],
  scheme: ColorScheme,
): [number, number, number] {
  const card = scheme === "light" ? CARD_BG_LIGHT : CARD_BG_DARK;
  return [
    LABEL_TINT_ALPHA * rgb[0] + (1 - LABEL_TINT_ALPHA) * card[0],
    LABEL_TINT_ALPHA * rgb[1] + (1 - LABEL_TINT_ALPHA) * card[1],
    LABEL_TINT_ALPHA * rgb[2] + (1 - LABEL_TINT_ALPHA) * card[2],
  ];
}

function rgbToHex([r, g, b]: readonly [number, number, number]): string {
  const channel = (value: number) =>
    Math.round(Math.min(255, Math.max(0, value))).toString(16).padStart(2, "0");
  return `#${channel(r)}${channel(g)}${channel(b)}`;
}

/**
 * Walk the label ink toward the scheme's contrast pole (white on dark cards,
 * black on light cards) until it clears WCAG AA. Same 4.5:1 loop and step size
 * as before; only the direction of travel depends on the card surface.
 */
function readableInk(
  base: readonly [number, number, number],
  background: readonly [number, number, number],
  scheme: ColorScheme,
): string {
  const target = scheme === "light" ? 0 : 255;
  for (let step = 0; step <= 50; step += 1) {
    const t = Math.min(1, step * 0.02);
    const ink: [number, number, number] = [
      Math.round(base[0] + (target - base[0]) * t),
      Math.round(base[1] + (target - base[1]) * t),
      Math.round(base[2] + (target - base[2]) * t),
    ];
    if (contrastRatio(ink, background) >= MIN_CONTRAST) return rgbToHex(ink);
  }
  return scheme === "light" ? "#000000" : "#ffffff";
}

/** Build a label chip style from an API color without trusting arbitrary CSS. */
export function labelStyle(
  color: string | null | undefined,
  scheme: ColorScheme = currentScheme(),
): CSSProperties {
  const hex = labelColorHex(color);
  if (!hex) return {};
  const base = hexToRgb(hex);
  const background = tintedBackground(base, scheme);
  const ink = readableInk(base, background, scheme);
  return {
    borderColor: hex,
    backgroundColor: `${hex}47`,
    color: ink,
    boxShadow: `inset 2px 0 0 ${hex}`,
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

const SOUND_PREF_KEY = "kb.kanban.sound";

export function readSoundPref(): boolean {
  try {
    return window.localStorage.getItem(SOUND_PREF_KEY) !== "off";
  } catch {
    return true;
  }
}

export function writeSoundPref(enabled: boolean): void {
  try {
    window.localStorage.setItem(SOUND_PREF_KEY, enabled ? "on" : "off");
  } catch {
    // ignore storage failures (private mode)
  }
}
