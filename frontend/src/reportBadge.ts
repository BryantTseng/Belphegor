/**
 * Live-aware label for the drawer's "📊 Report" button.
 *
 * The saved report summary lags behind an in-flight run: it still describes the
 * previous report until the new one is persisted. While the card is live the
 * badge must say so instead of surfacing that stale NEEDS_INPUT/DONE status.
 */
export function reportBadgeState(
  live: boolean,
  status: string | null | undefined,
): { text: string; status: string; title: string } {
  const trimmed = (status ?? "").trim();
  const normalized = trimmed || "NEEDS_INPUT";

  if (live) {
    return {
      text: "Working…",
      status: "LIVE",
      title: trimmed
        ? `A run is in progress; the previous saved report is ${normalized}.`
        : "A run is in progress.",
    };
  }

  return {
    text: normalized === "NEEDS_INPUT" ? "Needs input" : "Review",
    status: normalized,
    title: `Open the card's saved report (status: ${normalized})`,
  };
}
