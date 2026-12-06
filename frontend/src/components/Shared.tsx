import type { CSSProperties, ReactNode } from "react";
import type { CardLabel } from "../types";
import { labelStyle } from "../utils";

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

export function LabelChip({ label }: { label: CardLabel }) {
  return (
    <span className="kb-label" style={labelStyle(label.color)} title={label.title}>
      {label.title}
    </span>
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

export function StatusDot({ tone }: { tone: "live" | "queued" | "ok" | "error" | "idle" }) {
  return <span className={`kb-dot kb-dot-${tone}`} aria-hidden="true" />;
}
