// Pure label helpers shared by the board snapshot and the new-card picker.
//
// The bridge synthesizes a few labels that describe run metadata rather than
// user-authored board taxonomy (`model:…`, `session:…`, `access:…`). Those must
// never leak into the filter list or the create-card picker, so the predicate
// lives here and is reused everywhere labels are surfaced.

import type { CardLabel } from "./types";

/** Titles the bridge generates; never user-selectable. */
export const SYNTHETIC_LABEL_RE = /^(model|session|access):/i;

/**
 * Audit-status titles the bridge manages; never selectable when creating.
 *
 * `audit-request` is the bridge's transient "an audit was requested" marker, so
 * it must never be offered in the create-card picker either.
 */
export const AUDITED_LABEL_RE = /^(?:audited$|audit:|audit-request$)/i;

/** True when a label title is bridge-synthesized (case-insensitive prefix). */
export function isSyntheticLabel(title: string): boolean {
  return SYNTHETIC_LABEL_RE.test(title.trim());
}

/**
 * True when a label title is a bridge-managed audit status (`audited`, an
 * `audit:<flag>` entry, or the `audit-request` marker).
 *
 * These stay visible in the filter list (users filter by audit status), but must
 * never be attachable at creation time: they are bridge-managed audit state, not
 * user-authored taxonomy, and picking one would misrepresent a brand-new card.
 */
export function isAuditLabel(title: string): boolean {
  return AUDITED_LABEL_RE.test(title.trim());
}

/** True when a board label is something the user should see and pick. */
export function isSelectableLabel(label: CardLabel): boolean {
  return !isSyntheticLabel(label.title);
}

/**
 * Bridge-owned or configuration-owned titles: they may be attached to a card,
 * but never renamed, recolored or deleted from the board.
 */
export const IMMUTABLE_LABEL_RE =
  /^(?:(?:model|session|access|audit):|audited$|audit-request$)/i;

/** True when a label must not offer an edit/delete affordance. */
export function isImmutableLabel(title: string, triggerLabel?: string | null): boolean {
  const trimmed = title.trim();
  if (IMMUTABLE_LABEL_RE.test(trimmed)) return true;
  const trigger = (triggerLabel ?? "").trim();
  return trigger.length > 0 && trimmed.toLowerCase() === trigger.toLowerCase();
}

/**
 * True when a label may be attached from the create-card picker.
 *
 * Stricter than {@link isSelectableLabel}: audit-status labels stay filterable
 * but are not offered when creating a card.
 */
export function isPickableLabel(label: CardLabel): boolean {
  return isSelectableLabel(label) && !isAuditLabel(label.title);
}

/** Board labels with synthetic titles removed, preserving board order. */
export function selectableLabels(labels: readonly CardLabel[]): CardLabel[] {
  return labels.filter(isSelectableLabel);
}

/** Board labels safe to offer in the create-card picker, preserving order. */
export function pickableLabels(labels: readonly CardLabel[]): CardLabel[] {
  return labels.filter(isPickableLabel);
}

/**
 * Card labels that are not already represented in the editable label picker
 * (matched by normalized title), preserving card order.
 */
export function unrepresentedLabels(
  cardLabels: readonly CardLabel[],
  editableLabels: readonly CardLabel[],
): CardLabel[] {
  const titles = new Set(editableLabels.map((item) => item.title.trim().toLowerCase()));
  return cardLabels.filter((item) => !titles.has(item.title.trim().toLowerCase()));
}

/** Shape POST /api/kanban/cards accepts for the `labels` field. */
export interface SelectedLabelPayload {
  title: string;
  color?: string | null;
}

/**
 * Map selected label ids to the create-card payload.
 *
 * - Preserves board order (never click/insertion order).
 * - Ignores ids that are not on the board snapshot.
 * - Skips non-pickable labels defensively (synthetic and audit-status), even
 *   if an id slipped through.
 * - Dedupes repeated ids while keeping the first occurrence.
 * - Omits a missing/null color instead of sending an empty value.
 */
export function selectedLabelPayload(
  labels: readonly CardLabel[],
  selectedIds: ReadonlySet<string>,
): SelectedLabelPayload[] {
  const payload: SelectedLabelPayload[] = [];
  const seen = new Set<string>();

  for (const label of labels) {
    if (!selectedIds.has(label.id) || seen.has(label.id)) continue;
    if (!isPickableLabel(label)) continue;
    seen.add(label.id);
    payload.push(
      label.color == null ? { title: label.title } : { title: label.title, color: label.color },
    );
  }

  return payload;
}
