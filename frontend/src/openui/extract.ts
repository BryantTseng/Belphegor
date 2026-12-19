/** Extracts fenced ```openui blocks rendered by the Rust markdown renderer. */

const OPENUI_BLOCK = /<pre><code class="lang-openui(?:\s[^"]*)?">([\s\S]*?)<\/code><\/pre>/gi;

const ENTITIES: Record<string, string> = {
  amp: "&",
  lt: "<",
  gt: ">",
  quot: '"',
  "#x27": "'",
  "#39": "'",
  apos: "'",
};

function decodeEntities(text: string): string {
  return text.replace(
    /&(amp|lt|gt|quot|#x27|#39|apos);/gi,
    (match, name: string) => ENTITIES[name.toLowerCase()] ?? match,
  );
}

export interface ExtractedOpenUiBlocks {
  blocks: string[];
  html: string;
}

export function extractOpenUiBlocks(html: string): ExtractedOpenUiBlocks {
  if (!html) return { blocks: [], html: html ?? "" };
  const blocks: string[] = [];
  const remaining = html.replace(OPENUI_BLOCK, (_match, code: string) => {
    blocks.push(decodeEntities(code));
    return "";
  });
  return { blocks, html: remaining };
}
