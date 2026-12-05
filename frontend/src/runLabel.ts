import type { Run } from "./types";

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

/** Human name for a run kind; unknown/missing kinds fall back to `Run`. */
export function kindLabel(kind?: string | null): string {
  return KIND_LABELS[normalizeKind(kind)] ?? "Run";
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
  return clean(run.label) || clean(run.trigger) || kindLabel(run.kind);
}

/**
 * The meaningful title for a run, with a compact kind marker prepended only
 * when the headline does not already mention that kind (e.g. `Plan — Fix the
 * drawer`). Row chips already show the kind, so they use `runHeadline`.
 */
export function runIntent(run: Run): string {
  const label = clean(run.label);
  const trigger = clean(run.trigger);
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
  const status = clean(run.status) || "unknown";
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
  const model = clean(run.model);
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
  parts.push(clean(run.status) || "unknown");
  parts.push(kindLabel(run.kind));

  const label = clean(run.label);
  const trigger = clean(run.trigger);
  const title = label || trigger || kindLabel(run.kind);
  parts.push(title);
  if (trigger && trigger !== title) parts.push(`trigger: ${trigger}`);

  const range = formatRunRange(run, now);
  const duration = runDuration(run, now);
  if (range) parts.push(duration ? `${range} (${duration})` : range);
  const model = clean(run.model);
  if (model) parts.push(model);
  parts.push(subagentCountLabel(count));
  const head = shortCommit(run.git_footer);
  if (head) parts.push(`HEAD ${head}`);

  const session = clean(run.session_id);
  if (session) parts.push(`session ${session}`);
  return parts.join(" · ");
}
