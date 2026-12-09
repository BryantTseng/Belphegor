import type { CardStatus } from "./utils";

/**
 * Delete-card helpers, kept React-free so `node --test` can import this module
 * directly (the dialog itself lives in components/ConfirmDialog.tsx).
 */

/**
 * Queued, idle and finished cards may be deleted. A card with a live turn or an
 * audit in flight is refused: the bridge cannot delete a card out from under a
 * running process (the backend answers 409).
 */
export function canDeleteCard(
  status: Pick<CardStatus, "tone" | "kind"> | null | undefined,
): boolean {
  if (!status) return true;
  if (status.kind === "audit") return false;
  if (status.tone === "live") return false;
  return true;
}

/** Copy for the generic confirmation dialog. */
export interface DeleteCardPrompt {
  heading: string;
  body: string;
  confirm: string;
}

/**
 * Dialog copy for deleting a card. The title is trimmed; a missing title falls
 * back to "this card" instead of rendering an empty pair of quotes.
 */
export function deleteCardPrompt(title: string): DeleteCardPrompt {
  const name = title.trim() || "this card";
  return {
    heading: `Delete "${name}"?`,
    body:
      "The card and its comments, attachments, reports, run history and task " +
      "workspace will be permanently deleted. This cannot be undone.",
    confirm: "Delete card",
  };
}
