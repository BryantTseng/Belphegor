import type { CSSProperties, ReactNode } from "react";
import type { CardLabel } from "../types";
import { labelColorHex, labelStyle } from "../utils";

export function Spinner({ label }: { label?: string }) {
  return <span className="kb-spinner" role="status" aria-label={label ?? "Loading"} />;
}

export function EmptyState({ children }: { children: ReactNode }) {
  return <div className="kb-empty">{children}</div>;
}

export function ErrorNotice({ error, onRetry }: { error: unknown; onRetry?: () => void }) {
  const message = error instanceof Error ? error.message : "Something went wrong";
  return (
    <div className="kb-error" role="alert">
      <span>{message}</span>
      {onRetry ? (
        <button type="button" className="kb-btn kb-btn-sm" onClick={onRetry}>
          Retry
        </button>
      ) : null}
    </div>
  );
}

export function Skeleton({ lines = 3, style }: { lines?: number; style?: CSSProperties }) {
  return (
    <div className="kb-skeleton" style={style} aria-hidden="true">
      {Array.from({ length: lines }, (_, i) => (
        <div key={i} className="kb-skeleton-line" style={{ width: `${92 - i * 14}%` }} />
      ))}
    </div>
  );
}

export function LabelChip({
  label,
  variant = "chip",
}: {
  label: CardLabel;
  variant?: "chip" | "tag";
}) {
  if (variant === "tag") {
    const hex = labelColorHex(label.color);
    return (
      <span
        className={`kb-label kb-tag`}
        style={hex ? ({ "--kb-label-hue": hex } as CSSProperties) : undefined}
        title={label.title}
      >
        <span className="kb-tag-dot" aria-hidden="true" />
        {label.title}
      </span>
    );
  }
  return (
    <span className="kb-label" style={labelStyle(label.color)} title={label.title}>
      {label.title}
    </span>
  );
}

/** Monochrome comment bubble used by card/list metadata rows. */
export function CommentIcon() {
  return (
    <svg
      viewBox="0 0 16 16"
      width={12}
      height={12}
      fill="none"
      stroke="currentColor"
      strokeWidth={1.5}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable="false"
    >
      <path d="M2.5 3.5h11a1 1 0 0 1 1 1v6a1 1 0 0 1-1 1H6.5L3.5 14v-2.5h-1a1 1 0 0 1-1-1v-6a1 1 0 0 1 1-1Z" />
    </svg>
  );
}

/** Monochrome checklist square used by card/list metadata rows. */
export function ChecklistIcon() {
  return (
    <svg
      viewBox="0 0 16 16"
      width={12}
      height={12}
      fill="none"
      stroke="currentColor"
      strokeWidth={1.5}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable="false"
    >
      <rect x="2.5" y="2.5" width="11" height="11" rx="1.5" />
      <path d="m5.5 8 1.75 1.75L10.75 6" />
    </svg>
  );
}

/** Monochrome paperclip used by card metadata rows. */
export function PaperclipIcon() {
  return (
    <svg
      viewBox="0 0 16 16"
      width={12}
      height={12}
      fill="none"
      stroke="currentColor"
      strokeWidth={1.5}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable="false"
    >
      <path d="M13.5 7.5 8.2 12.8a3 3 0 0 1-4.24-4.24l5.3-5.3a2 2 0 0 1 2.83 2.83l-5.3 5.3a1 1 0 0 1-1.41-1.41l4.95-4.95" />
    </svg>
  );
}

/**
 * Renders API-provided, server-sanitized `body_html`. This is the ONLY place
 * dangerouslySetInnerHTML is allowed; every other value is rendered as text.
 */
export function SafeHtml({ html, text }: { html?: string | null; text?: string | null }) {
  if (html) {
    return <div className="kb-markdown" dangerouslySetInnerHTML={{ __html: html }} />;
  }
  if (text) return <div className="kb-text">{text}</div>;
  return <div className="kb-muted">No description.</div>;
}

/** Tones a status dot can render; the CSS defines one static color per tone. */
export type StatusTone =
  | "live"
  | "queued"
  | "ok"
  | "error"
  | "idle"
  | "needs"
  | "cancelled"
  | "stalled";

export function StatusDot({ tone }: { tone: StatusTone }) {
  return <span className={`kb-dot kb-dot-${tone}`} aria-hidden="true" />;
}
