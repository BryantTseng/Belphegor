import type { ActivityNode, Run } from "./types";

/**
 * Pure formatting helpers for run labels. Kept free of runtime imports from
 * other src modules so `node --test` can import it directly (mirrors
 * `runScope.ts`). Type-only imports are erased by Node's type stripping.
 */

/** Scope selector options must stay readable inside the 240px select. */
export const MAX_OPTION_LENGTH = 52;

const KIND_LABELS: Record<string, string> = {
  plan: "Plan",
  implement: "Implement",
  "follow-up": "Follow-up",
  resume: "Resume",
  new: "New session",
  "new-session": "New session",
};

function clean(value: string | null | undefined): string {
  return (value ?? "").trim();
}

/** Bridge-authored comment markers (`[bridge:answers]`) shown as plain copy. */
const BRIDGE_MARKERS: Record<string, string> = {
  answers: "Answered questions",
};

/** A run label/trigger with bridge markers replaced by readable text. */
function cleanLabel(value: string | null | undefined): string {
  const text = clean(value);
  const match = text.match(/^\[bridge:([a-z_-]+)\]\s*(.*)$/is);
  if (!match) return text;
  const marker = BRIDGE_MARKERS[match[1].toLowerCase()] ?? sentenceCase(match[1]);
  const rest = match[2].trim();
  return rest ? `${marker}: ${rest}` : marker;
}

/** The run's model, minus the CLI's `<synthetic>` placeholder for error turns. */
function cleanModel(value: string | null | undefined): string {
  const model = clean(value);
  return model === "<synthetic>" ? "" : model;
}

function parseTs(value: string | null | undefined): number | null {
  const text = clean(value);
  if (!text) return null;
  const parsed = Date.parse(text);
  return Number.isFinite(parsed) ? parsed : null;
}

function pad2(value: number): string {
  return String(value).padStart(2, "0");
}

function clockFromMs(ms: number): string {
  const date = new Date(ms);
  return `${pad2(date.getHours())}:${pad2(date.getMinutes())}`;
}

/** Local `HH:MM` for a timestamp, or an em dash when it cannot be parsed. */
export function formatClock(value: string | null | undefined): string {
  const ms = parseTs(value);
  return ms == null ? "—" : clockFromMs(ms);
}

/** Compact duration: `45s`, `12m`, `1h 05m`, `2h`. */
export function formatDuration(ms: number | null): string {
  if (ms == null || !Number.isFinite(ms)) return "";
  const totalSeconds = Math.floor(Math.max(0, ms) / 1000);
  if (totalSeconds < 60) return `${totalSeconds}s`;
  const totalMinutes = Math.floor(totalSeconds / 60);
  if (totalMinutes < 60) return `${totalMinutes}m`;
  const hours = Math.floor(totalMinutes / 60);
  const minutes = totalMinutes % 60;
  return minutes === 0 ? `${hours}h` : `${hours}h ${minutes}m`;
}

/**
 * Live elapsed duration: `45s`, `4m 32s`, `1h 5m`, `1h`. Negatives clamp to
 * `0s`; null/non-finite inputs render "".
 */
export function formatLiveDuration(ms: number | null): string {
  if (ms == null || !Number.isFinite(ms)) return "";
  const totalSeconds = Math.max(0, Math.floor(ms / 1000));
  if (totalSeconds < 60) return `${totalSeconds}s`;
  const totalMinutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  if (totalMinutes < 60) return `${totalMinutes}m ${seconds}s`;
  const hours = Math.floor(totalMinutes / 60);
  const minutes = totalMinutes % 60;
  return minutes === 0 ? `${hours}h` : `${hours}h ${minutes}m`;
}

/**
 * `HH:MM–HH:MM`, `HH:MM–now` for a live run when `now` is supplied, `HH:MM`
 * when the run has not ended and no clock is given, or "" without a start.
 */
function formatRunRange(run: Run, now?: number | null): string {
  const start = parseTs(run.started_at);
  if (start == null) return "";
  const end = parseTs(run.ended_at);
  if (end != null) return `${clockFromMs(start)}–${clockFromMs(end)}`;
  return now == null ? clockFromMs(start) : `${clockFromMs(start)}–now`;
}

function runDuration(run: Run, now?: number | null): string {
  const start = parseTs(run.started_at);
  const end = parseTs(run.ended_at);
  if (start != null && end != null) return formatDuration(end - start);
  if (start != null && end == null && now != null && Number.isFinite(now)) {
    return formatLiveDuration(Math.max(0, now - start));
  }
  return "";
}

function normalizeKind(kind: string | null | undefined): string {
  return clean(kind).toLowerCase().replace(/[\s_]+/g, "-");
}

/**
 * Friendly copy for a run status. Keys are lowercased with `-`/space collapsed
 * to `_` first. Interrupted/stopped states share one explicit badge so a turn
 * cancelled by the user never looks like a fresh running one.
 */
const STATUS_TEXT: Record<string, string> = {
  running: "Running",
  in_progress: "Running",
  inprogress: "Running",
  queued: "Queued",
  done: "Done",
  completed: "Done",
  complete: "Done",
  finished: "Done",
  success: "Done",
  needs_input: "Needs input",
  need_input: "Needs input",
  needs_action: "Needs action",
  needs_review: "Needs review",
  blocked: "Blocked",
  waiting: "Waiting",
  failed: "Failed",
  failure: "Failed",
  error: "Error",
  cancelled: "⏹ Interrupted",
  canceled: "⏹ Interrupted",
  interrupted: "⏹ Interrupted",
  stopped: "⏹ Interrupted",
  stalled: "Stalled",
};

const STATUS_CANCEL_RE = /cancel|stopped?\b|interrupt|abort|kill/i;

/** Sentence-case an unrecognized status so a raw enum never reaches the UI. */
function sentenceCase(value: string): string {
  const words = clean(value).toLowerCase().replace(/[_-]+/g, " ").trim();
  if (!words) return "Unknown";
  return words.charAt(0).toUpperCase() + words.slice(1);
}

/**
 * Badge text for a run: `Done`, `Needs input`, `⏹ Interrupted`, `Stalled`, …
 * The explicit interrupted/stalled flags win over a status that may still look
 * active, and unknown statuses are sentence-cased instead of echoed verbatim.
 */
export function runStatusLabel(
  run: Pick<Run, "status" | "interrupted" | "interrupt_reason" | "stalled">,
): string {
  if (run.interrupted || clean(run.interrupt_reason)) return STATUS_TEXT.cancelled;
  if (run.stalled) return STATUS_TEXT.stalled;
  const status = clean(run.status);
  if (!status) return "Unknown";
  const known = STATUS_TEXT[status.toLowerCase().replace(/[\s-]+/g, "_")];
  if (known) return known;
  if (STATUS_CANCEL_RE.test(status)) return STATUS_TEXT.cancelled;
  return sentenceCase(status);
}

/** Human name for a run kind; unknown/missing kinds fall back to `Run`. */
export function kindLabel(kind?: string | null): string {
  return KIND_LABELS[normalizeKind(kind)] ?? "Run";
}

/** Role badge for an activity node: `role`, then `kind`, then `agent`. */
export function nodeRoleLabel(node: Pick<ActivityNode, "kind" | "role">): string {
  return clean(node.role) || clean(node.kind) || "agent";
}

/** Compact marker used to prefix a label that does not already name the kind. */
function kindMarker(kind?: string | null): string {
  const label = kindLabel(kind);
  if (label === "Run") return "";
  return label.replace(/\s+session$/i, "");
}

function mentionsKind(text: string, marker: string): boolean {
  const haystack = text.toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
  const needle = marker.toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
  return needle.length > 0 && haystack.includes(needle);
}

/** The unmarked title for a run: its label, then trigger, then the kind. */
export function runHeadline(run: Run): string {
  return cleanLabel(run.label) || cleanLabel(run.trigger) || kindLabel(run.kind);
}

/**
 * The meaningful title for a run, with a compact kind marker prepended only
 * when the headline does not already mention that kind (e.g. `Plan — Fix the
 * drawer`). Row chips already show the kind, so they use `runHeadline`.
 */
export function runIntent(run: Run): string {
  const label = cleanLabel(run.label);
  const trigger = cleanLabel(run.trigger);
  const base = runHeadline(run);
  if (!label && !trigger) return base;
  const marker = kindMarker(run.kind);
  if (!marker || mentionsKind(base, marker)) return base;
  return `${marker} — ${base}`;
}

function positiveInt(value: number | null | undefined): number | null {
  if (typeof value !== "number" || !Number.isFinite(value)) return null;
  const parsed = Math.trunc(value);
  return parsed > 0 ? parsed : null;
}

/** `#4/7` when both are known, `#4` with only the index, otherwise "". */
export function runIndexLabel(run: Run): string {
  const index = positiveInt(run.index);
  if (index == null) return "";
  const total = positiveInt(run.total);
  return total != null && total >= index ? `#${index}/${total}` : `#${index}`;
}

function clipIntent(intent: string, max: number): string {
  if (max <= 0) return "";
  if (intent.length <= max) return intent;
  if (max === 1) return "…";
  return `${intent.slice(0, max - 1).trimEnd()}…`;
}

/**
 * One-line scope option: `#4/7 · 10:11 · DONE — Fix comment author alignment`.
 * Only the intent is clipped; the index/time/status prefix stays readable.
 */
export function runOptionLabel(run: Run): string {
  const status = runStatusLabel(run);
  const prefix = [runIndexLabel(run), formatClock(run.started_at), status]
    .filter(Boolean)
    .join(" · ");
  const intent = runIntent(run);
  const full = `${prefix} — ${intent}`;
  if (full.length <= MAX_OPTION_LENGTH) return full;
  const room = MAX_OPTION_LENGTH - prefix.length - 3; // " — "
  if (room <= 1) return prefix;
  return `${prefix} — ${clipIntent(intent, room)}`;
}

/** `1 subagent`, `3 subagents`, `0 subagents`. */
export function subagentCountLabel(count: number): string {
  const safe = Number.isFinite(count) ? Math.max(0, Math.trunc(count)) : 0;
  return `${safe} subagent${safe === 1 ? "" : "s"}`;
}

/** Short commit hash from a backend git footer (`commit \`abc1234\``), or "". */
export function shortCommit(footer: string | null | undefined): string {
  const text = clean(footer);
  if (!text) return "";
  const match =
    text.match(/(?:commit|head)\s*:?\s*`?([0-9a-f]{7,40})`?/i) ??
    text.match(/`([0-9a-f]{7,40})`/i) ??
    text.match(/\b([0-9a-f]{7,40})\b/i);
  return match ? match[1].slice(0, 7).toLowerCase() : "";
}

/**
 * Second-line detail: `10:11–10:23 (12m) · model · 3 subagents · HEAD abc1234`.
 * Missing time/model/commit parts are omitted cleanly.
 */
export function runMetaLabel(run: Run, count: number, now?: number | null): string {
  const parts: string[] = [];
  const range = formatRunRange(run, now);
  const duration = runDuration(run, now);
  if (range) parts.push(duration ? `${range} (${duration})` : range);
  const model = cleanModel(run.model);
  if (model) parts.push(model);
  parts.push(subagentCountLabel(count));
  const head = shortCommit(run.git_footer);
  if (head) parts.push(`HEAD ${head}`);
  return parts.join(" · ");
}

/** Full tooltip for a run row/option, including the opaque session id. */
export function runTitle(run: Run, count: number, now?: number | null): string {
  const parts: string[] = [];
  const index = runIndexLabel(run);
  if (index) parts.push(index);
  parts.push(runStatusLabel(run));
  parts.push(kindLabel(run.kind));

  const label = cleanLabel(run.label);
  const trigger = cleanLabel(run.trigger);
  const title = label || trigger || kindLabel(run.kind);
  parts.push(title);
  if (trigger && trigger !== title) parts.push(`trigger: ${trigger}`);

  const range = formatRunRange(run, now);
  const duration = runDuration(run, now);
  if (range) parts.push(duration ? `${range} (${duration})` : range);
  const model = cleanModel(run.model);
  if (model) parts.push(model);
  parts.push(subagentCountLabel(count));
  const head = shortCommit(run.git_footer);
  if (head) parts.push(`HEAD ${head}`);

  const session = clean(run.session_id);
  if (session) parts.push(`session ${session}`);
  return parts.join(" · ");
}

// ---------------------------------------------------------------------------
// Run badges (Agents view)
// ---------------------------------------------------------------------------

/**
 * Distinguishable accent colors for run badges. Deliberately avoids the status
 * greens/reds/ambers so a badge never reads as a health signal.
 */
export const RUN_BADGE_COLORS: string[] = [
  "#7dd3fc",
  "#c4b5fd",
  "#f472b6",
  "#5eead4",
  "#a5b4fc",
  "#e879f9",
  "#93c5fd",
  "#2dd4bf",
];

/** Neutral color for subagents the backend could not attribute to a run. */
const UNATTRIBUTED_COLOR_DARK = "#8b949e";
const UNATTRIBUTED_COLOR_LIGHT = "#57606a";

/**
 * Scheme-aware neutral for the unattributed bucket. Mirrors the board scheme
 * detection without importing utils, so this module stays node-test-safe.
 */
function unattributedColor(): string {
  if (typeof document !== "undefined") {
    const theme = document.documentElement?.dataset?.theme;
    if (theme === "dark") return UNATTRIBUTED_COLOR_DARK;
    if (theme === "light") return UNATTRIBUTED_COLOR_LIGHT;
  }
  if (typeof window !== "undefined" && typeof window.matchMedia === "function") {
    try {
      return window.matchMedia("(prefers-color-scheme: dark)").matches
        ? UNATTRIBUTED_COLOR_DARK
        : UNATTRIBUTED_COLOR_LIGHT;
    } catch {
      // Fall through to the dark default.
    }
  }
  return UNATTRIBUTED_COLOR_DARK;
}

/** A run badge: one per run, plus an optional unattributed bucket. */
export interface RunBadge {
  /** Run id, or "" for the unattributed bucket. */
  runId: string;
  /** "#4" when the run has an index, "run" otherwise, "—" unattributed. */
  short: string;
  /** Hex color, stable for a given run. */
  color: string;
  /** `runIndexLabel(run)` e.g. "#4/7"; "" when unknown. */
  indexLabel: string;
  /** `runIntent(run)`, or "Unattributed" for the bucket. */
  intent: string;
  /** Full tooltip text. */
  title: string;
  /** Attributed non-root subagent nodes for this run. */
  count: number;
}

/** Badges for every run plus the unattributed bucket and legend order. */
export interface RunBadgeIndex {
  byRun: Record<string, RunBadge>;
  unattributed: RunBadge | null;
  /** Runs with count > 0, in the same order as the `runs[]` input. */
  legend: RunBadge[];
}

/**
 * Mirrors `runScope.isRootNode` locally: `runLabel` stays free of runtime
 * imports so `node --test` can import it directly.
 */
function isRootNode(node: ActivityNode): boolean {
  return node.kind === "main" || node.parent_id == null;
}

/** Non-empty, trimmed run id, or "" when the node is unattributed. */
function badgeRunId(node: ActivityNode): string {
  return clean(node.run_id);
}

/**
 * FNV-1a 32-bit hash. Used as the fallback color seed for runs without an
 * index so the same `run_id` always lands on the same palette entry.
 */
function stableHash(text: string): number {
  let hash = 2166136261;
  for (let i = 0; i < text.length; i += 1) {
    hash ^= text.charCodeAt(i);
    hash = Math.imul(hash, 16777619);
  }
  return hash >>> 0;
}

/** Deterministic color: by run index when positive, else by `run_id` hash. */
export function runBadgeColor(run: Run): string {
  const index = positiveInt(run.index);
  if (index != null) {
    return RUN_BADGE_COLORS[(index - 1) % RUN_BADGE_COLORS.length];
  }
  return RUN_BADGE_COLORS[stableHash(clean(run.run_id)) % RUN_BADGE_COLORS.length];
}

/** Compact badge label: "#4" when indexed, otherwise "run". */
export function runBadgeShort(run: Run): string {
  const index = positiveInt(run.index);
  return index == null ? "run" : `#${index}`;
}

function runBadge(run: Run, count: number): RunBadge {
  return {
    runId: run.run_id,
    short: runBadgeShort(run),
    color: runBadgeColor(run),
    indexLabel: runIndexLabel(run),
    intent: runIntent(run),
    title: runTitle(run, count),
    count,
  };
}

function unattributedBadge(count: number): RunBadge {
  return {
    runId: "",
    short: "—",
    color: unattributedColor(),
    indexLabel: "",
    intent: "Unattributed",
    title: `Unattributed · ${subagentCountLabel(count)}`,
    count,
  };
}

/**
 * Spoken/ARIA text for a badge: `run #4/7 (…)` for an indexed run, `run (…)`
 * for a legacy run without an index, and `unattributed agent` for the bucket.
 * The prefix never doubles up as "run run …".
 */
export function runBadgeAria(badge: RunBadge): string {
  if (!badge.runId || badge.intent === "Unattributed") return "unattributed agent";
  const suffix = badge.intent ? ` (${badge.intent})` : "";
  return badge.indexLabel ? `run ${badge.indexLabel}${suffix}` : `run${suffix}`;
}

/**
 * Build the Agents-view badge index from the card runs and activity nodes.
 * Only non-root nodes with a non-empty `run_id` count toward a run; the rest
 * form the unattributed bucket (present only when it has members).
 */
export function buildRunBadges(runs: Run[], nodes: ActivityNode[]): RunBadgeIndex {
  const counts: Record<string, number> = {};
  let unattributedCount = 0;

  for (const node of nodes) {
    if (isRootNode(node)) continue;
    const runId = badgeRunId(node);
    if (runId) {
      counts[runId] = (counts[runId] ?? 0) + 1;
    } else {
      unattributedCount += 1;
    }
  }

  const byRun: Record<string, RunBadge> = {};
  const legend: RunBadge[] = [];
  for (const run of runs) {
    const count = counts[run.run_id] ?? 0;
    const badge = runBadge(run, count);
    byRun[run.run_id] = badge;
    if (count > 0) legend.push(badge);
  }

  return {
    byRun,
    unattributed: unattributedCount > 0 ? unattributedBadge(unattributedCount) : null,
    legend,
  };
}

/**
 * The badge for an activity node: null for roots/main nodes (they belong to no
 * run badge) and unknown run ids; the unattributed bucket for empty run ids.
 */
export function runBadgeForNode(index: RunBadgeIndex, node: ActivityNode): RunBadge | null {
  if (isRootNode(node)) return null;
  const runId = badgeRunId(node);
  if (!runId) return index.unattributed;
  return index.byRun[runId] ?? null;
}
