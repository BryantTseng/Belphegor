/**
 * Pure multi-select state for the native /kanban board.
 *
 * React-free and DOM-free so the node:test suite can load it directly.
 * Callers own the anchor; these helpers only return a new (or unchanged)
 * selection set.
 */

/** Add the id when missing, remove it when present. Always returns a new set. */
export function toggleSelection(selected: ReadonlySet<string>, id: string): Set<string> {
  const next = new Set(selected);
  if (next.has(id)) next.delete(id);
  else next.add(id);
  return next;
}

/**
 * Add the inclusive range between anchor and target. A missing anchor/target
 * only adds the target, and existing selections outside the range are kept.
 */
export function extendSelection(
  selected: ReadonlySet<string>,
  orderedIds: readonly string[],
  anchorId: string | null,
  targetId: string,
): Set<string> {
  const next = new Set(selected);
  const from = anchorId == null ? -1 : orderedIds.indexOf(anchorId);
  const to = orderedIds.indexOf(targetId);
  if (from === -1 || to === -1) {
    next.add(targetId);
    return next;
  }
  const start = Math.min(from, to);
  const end = Math.max(from, to);
  for (let index = start; index <= end; index += 1) next.add(orderedIds[index]);
  return next;
}

/**
 * Drop ids that no longer exist. Returns the SAME reference when nothing was
 * dropped, so callers can skip the React state update.
 */
export function pruneSelection(
  selected: ReadonlySet<string>,
  existingIds: Iterable<string>,
): ReadonlySet<string> {
  const keep = new Set(existingIds);
  for (const id of selected) {
    if (!keep.has(id)) {
      const next = new Set<string>();
      for (const kept of selected) if (keep.has(kept)) next.add(kept);
      return next;
    }
  }
  return selected;
}
