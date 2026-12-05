// Pure label helpers shared by the board snapshot and the new-card picker.
//
// The bridge synthesizes a few labels that describe run metadata rather than
// user-authored board taxonomy (`model:…`, `session:…`, `access:…`). Those must
// never leak into the filter list or the create-card picker, so the predicate
// lives here and is reused everywhere labels are surfaced.

import type { CardLabel } from "./types";

/** Titles the bridge generates; never user-selectable. */
export const SYNTHETIC_LABEL_RE = /^(model|session|access):/i;

/** True when a label title is bridge-synthesized (case-insensitive prefix). */
export function isSyntheticLabel(title: string): boolean {
  return SYNTHETIC_LABEL_RE.test(title.trim());
}

/** True when a board label is something the user should see and pick. */
export function isSelectableLabel(label: CardLabel): boolean {
  return !isSyntheticLabel(label.title);
}

/** Board labels with synthetic titles removed, preserving board order. */
export function selectableLabels(labels: readonly CardLabel[]): CardLabel[] {
  return labels.filter(isSelectableLabel);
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
 * - Skips synthetic labels defensively, even if an id slipped through.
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
    if (!isSelectableLabel(label)) continue;
    seen.add(label.id);
    payload.push(
      label.color == null ? { title: label.title } : { title: label.title, color: label.color },
    );
  }

  return payload;
}
