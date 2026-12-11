export interface SelectMenuOption {
  id: string;
  label: string;
  color?: string | null;
  title?: string | null;
}

/** Index of the option matching `value`, or -1 when the value is absent. */
export function selectedOptionIndex(
  options: ReadonlyArray<SelectMenuOption>,
  value: string,
): number {
  return options.findIndex((option) => option.id === value);
}

/**
 * Move the active index by `delta`, wrapping around both ends of the list.
 * Returns -1 for an empty list, otherwise an index in 0..count-1.
 */
export function moveActiveIndex(current: number, delta: number, count: number): number {
  if (count <= 0) return -1;
  if (current < 0) return delta < 0 ? count - 1 : 0;
  return (((current + delta) % count) + count) % count;
}

/**
 * Case-insensitive prefix search that starts just after `from` and wraps.
 * Returns the matching option index, or -1 when nothing matches.
 */
export function typeaheadIndex(
  options: ReadonlyArray<SelectMenuOption>,
  query: string,
  from: number,
): number {
  if (options.length === 0 || query.length === 0) return -1;
  const needle = query.toLowerCase();
  for (let step = 1; step <= options.length; step += 1) {
    const index = (((from + step) % options.length) + options.length) % options.length;
    if (options[index]?.label.toLowerCase().startsWith(needle)) return index;
  }
  return -1;
}
