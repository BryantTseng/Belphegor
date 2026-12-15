import type { PrLink } from "./types";

function isOpen(link: PrLink): boolean {
  return link.state?.toLowerCase() === "open";
}

function prNumber(link: PrLink): number | null {
  if (link.number == null || link.number === "") return null;
  const value = Number(link.number);
  return Number.isFinite(value) ? value : null;
}

function dedupeKey(link: PrLink): string {
  if (link.repo && link.number != null && link.number !== "") {
    return `${link.repo}#${link.number}`;
  }
  return `url:${link.url.trim()}`;
}

/** Display order: open PRs first, then highest number descending, non-numeric last. */
function orderedPrLinks(links: PrLink[]): PrLink[] {
  const seen = new Set<string>();
  const unique: Array<{ link: PrLink; index: number }> = [];
  links.forEach((link) => {
    const key = dedupeKey(link);
    if (seen.has(key)) return;
    seen.add(key);
    unique.push({ link, index: unique.length });
  });
  return unique
    .sort((a, b) => {
      const openDiff = Number(isOpen(b.link)) - Number(isOpen(a.link));
      if (openDiff !== 0) return openDiff;
      const an = prNumber(a.link);
      const bn = prNumber(b.link);
      if (an !== null && bn !== null) return bn - an || a.index - b.index;
      if (an !== null) return -1;
      if (bn !== null) return 1;
      return a.index - b.index;
    })
    .map((entry) => entry.link);
}

/** The single PR to show in the summary row. */
export function primaryPrLink(links: PrLink[]): PrLink | null {
  return orderedPrLinks(links)[0] ?? null;
}

/** The remaining PRs in display order (excluding the primary). */
export function olderPrLinks(links: PrLink[]): PrLink[] {
  return orderedPrLinks(links).slice(1);
}
