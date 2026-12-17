import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const boardCssPath = path.resolve(here, "../src/styles/board.css");
const rawCss = fs.readFileSync(boardCssPath, "utf8");
// Strip CSS comments so assertions only match active declarations.
const css = rawCss.replace(/\/\*[\s\S]*?\*\//g, "");

function extractRuleBlock(source: string, selectorPattern: RegExp): string {
  const match = source.match(selectorPattern);
  assert.ok(match, `expected CSS rule matching ${selectorPattern}`);
  return match[1];
}

test(".kb-drawer defines --kb-drawer-radius and updates it under max-width: 1000px", () => {
  const drawerBlock = extractRuleBlock(css, /(?:^|\n)\.kb-drawer\s*\{([^}]*)\}/);
  assert.match(drawerBlock, /--kb-drawer-radius:\s*16px\s*;/);
  assert.match(
    drawerBlock,
    /border-radius:\s*var\(--kb-drawer-radius\)\s+var\(--kb-drawer-radius\)\s+0\s+0\s*;/,
  );

  const mediaBlocks = Array.from(
    css.matchAll(/@media\s*\(max-width:\s*1000px\)\s*\{([\s\S]*?\n)\}/g),
    (m) => m[1],
  );
  assert.ok(mediaBlocks.length > 0, "expected @media (max-width: 1000px) block");
  const drawerMediaBlock = mediaBlocks.find((block) =>
    /\.kb-drawer,\s*\.kb-drawer-wide\s*\{/.test(block),
  );
  assert.ok(drawerMediaBlock, "expected .kb-drawer, .kb-drawer-wide rule in @media (max-width: 1000px)");
  const responsiveDrawerBlock = extractRuleBlock(
    drawerMediaBlock,
    /\.kb-drawer,\s*\.kb-drawer-wide\s*\{([^}]*)\}/,
  );
  assert.match(responsiveDrawerBlock, /--kb-drawer-radius:\s*12px\s*;/);
});

test(".kb-drawer-head resets leaked console.css header styles and curves only top corners", () => {
  const headBlock = extractRuleBlock(css, /(?:^|\n)\.kb-drawer-head\s*\{([^}]*)\}/);
  assert.match(headBlock, /background:\s*transparent\s*;/);
  assert.match(headBlock, /border:\s*0\s*;/);
  assert.match(headBlock, /border-bottom:\s*1px\s+solid\s+var\(--border\)\s*;/);

  const radiusMatch = headBlock.match(/border-radius:\s*([^;]+);/);
  assert.ok(radiusMatch, "expected border-radius on .kb-drawer-head");
  const radiusValue = radiusMatch[1].trim();
  assert.match(radiusValue, /--kb-drawer-radius/, "border-radius must reference --kb-drawer-radius");
  assert.match(radiusValue, /\s0\s+0$/, "border-radius must apply only to top corners (ending in 0 0)");
});

test(".kb-drawer-head-live::after inherits the header border-radius", () => {
  const liveAfterBlock = extractRuleBlock(
    css,
    /(?:^|\n)\.kb-drawer-head-live::after\s*\{([^}]*)\}/,
  );
  assert.match(liveAfterBlock, /border-radius:\s*inherit\s*;/);
});
