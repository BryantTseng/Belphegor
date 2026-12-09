import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

import { labelColorHex, labelStyle } from "../src/utils.ts";

/** Canonical Planka v2 label palette (name -> expected lowercase hex). */
const CANONICAL: Record<string, string> = {
  "muddy-grey": "#69655a",
  "autumn-leafs": "#c9b037",
  "morning-sky": "#52b9d5",
  "antique-blue": "#6c99bb",
  "egg-yellow": "#f9c423",
  "desert-sand": "#fad371",
  "dark-granite": "#8b8680",
  "fresh-salad": "#ced85e",
  "lagoon-blue": "#109dc0",
  "midnight-blue": "#0a63a0",
  "light-orange": "#fdae5f",
  "pumpkin-orange": "#ed9223",
  "light-concrete": "#afb0a4",
  "sunny-grass": "#beca02",
  "navy-blue": "#1d7299",
  "lilac-eyes": "#406cbd",
  "apricot-red": "#fc736c",
  "orange-peel": "#de692f",
  "silver-glint": "#a9a9a9",
  "bright-moss": "#96b352",
  "deep-ocean": "#004c70",
  "summer-sky": "#5d9cec",
  "berry-red": "#e83855",
  "light-cocoa": "#a85540",
  "grey-stone": "#aab2bd",
  "tank-green": "#8aa177",
  "coral-green": "#2b6a6c",
  "sugar-plum": "#7e86c7",
  "pink-tulip": "#e34f7c",
  "shady-rust": "#87564a",
  "wet-rock": "#83949b",
  "wet-moss": "#4a8753",
  "turquoise-sea": "#00858a",
  "lavender-fields": "#b287bd",
  "piggy-red": "#f97394",
  "light-mud": "#c7a57a",
  "gun-metal": "#4f6573",
  "modern-green": "#77ce87",
  "french-coast": "#00b4b1",
  "sweet-lilac": "#975298",
  "red-burgundy": "#ad5f7d",
  "pirate-gold": "#c08a12",
};

type Scheme = "light" | "dark";

/** Pinned chip composite bases (not imported from utils) per scheme. */
const CARD_BG: Record<Scheme, readonly [number, number, number]> = {
  light: [0xe2, 0xe1, 0xeb],
  dark: [0x32, 0x2d, 0x27],
};

/**
 * Token each pinned literal mirrors. The light board constant was approved as
 * the light *surface* (#E2E1EB), a slightly darker composite than the card
 * (#EBEAF1), so the contrast check is conservative; the dark constant is the
 * dark card (#322D27).
 */
const CARD_BG_TOKEN: Record<Scheme, string> = {
  light: "md-surface",
  dark: "md-surface-container-low",
};

const SCHEMES: Scheme[] = ["light", "dark"];

const CONSOLE_CSS = readFileSync(
  new URL("../../console/static/console.css", import.meta.url),
  "utf8",
);

/** Extract `--token: #rrggbb` values from one console.css scheme block. */
function consoleTokens(scheme: Scheme): Record<string, string> {
  const block =
    scheme === "light"
      ? CONSOLE_CSS.match(/^:root\s*\{([^}]*)\}/m)
      : CONSOLE_CSS.match(/^:root\[data-theme="dark"\]\s*\{([^}]*)\}/m);
  assert.ok(block, `console.css is missing the ${scheme} token block`);
  const tokens: Record<string, string> = {};
  for (const match of block[1].matchAll(/--([\w-]+)\s*:\s*(#[0-9a-fA-F]{6});/g)) {
    tokens[match[1]] = match[2].toLowerCase();
  }
  return tokens;
}

function parseRgb(hex: string): [number, number, number] {
  return [
    Number.parseInt(hex.slice(1, 3), 16),
    Number.parseInt(hex.slice(3, 5), 16),
    Number.parseInt(hex.slice(5, 7), 16),
  ];
}

function srgbChannel(value: number): number {
  const s = value / 255;
  return s <= 0.04045 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
}

function luminance(rgb: [number, number, number]): number {
  const [r, g, b] = rgb;
  return 0.2126 * srgbChannel(r) + 0.7152 * srgbChannel(g) + 0.0722 * srgbChannel(b);
}

/** 28% label hex composited over the scheme's card surface. */
function compositedBackground(hex: string, scheme: Scheme): [number, number, number] {
  const rgb = parseRgb(hex);
  const card = CARD_BG[scheme];
  return [
    0.28 * rgb[0] + 0.72 * card[0],
    0.28 * rgb[1] + 0.72 * card[1],
    0.28 * rgb[2] + 0.72 * card[2],
  ];
}

function contrast(a: [number, number, number], b: [number, number, number]): number {
  const la = luminance(a);
  const lb = luminance(b);
  const hi = Math.max(la, lb);
  const lo = Math.min(la, lb);
  return (hi + 0.05) / (lo + 0.05);
}

test("canonical Planka v2 colors resolve to their exact hexes", () => {
  for (const [name, hex] of Object.entries(CANONICAL)) {
    assert.equal(labelColorHex(name), hex, `expected ${name} -> ${hex}`);
  }
});

test("the palette covers all 42 canonical colors", () => {
  assert.equal(Object.keys(CANONICAL).length, 42);
});

test("pinned card backgrounds match the console.css scheme tokens", () => {
  for (const scheme of SCHEMES) {
    const tokens = consoleTokens(scheme);
    assert.deepEqual(
      CARD_BG[scheme],
      parseRgb(tokens[CARD_BG_TOKEN[scheme]]),
      `${scheme} chip background drifted from console/static/console.css --${CARD_BG_TOKEN[scheme]}`,
    );
  }
});

test("named color lookups are a few spot checks from the live board", () => {
  assert.equal(labelColorHex("egg-yellow"), "#f9c423");
  assert.equal(labelColorHex("lilac-eyes"), "#406cbd");
  assert.equal(labelColorHex("turquoise-sea"), "#00858a");
  assert.equal(labelColorHex("muddy-grey"), "#69655a");
});

test("legacy aliases still resolve", () => {
  assert.equal(labelColorHex("gunmetal"), "#4f6573");
  assert.equal(labelColorHex("tiny-red"), "#f87171");
  assert.equal(labelColorHex("sunny-yellow"), "#f9c423");
  assert.equal(labelColorHex("soft-blue"), "#7dd3fc");
});

test("named lookups are case-insensitive and trimmed", () => {
  assert.equal(labelColorHex("  Egg-Yellow  "), "#f9c423");
  assert.equal(labelColorHex("TURQUOISE-SEA"), "#00858a");
});

test("hex normalization expands short form and strips alpha", () => {
  assert.equal(labelColorHex("#abc"), "#aabbcc");
  assert.equal(labelColorHex("#AABBCC"), "#aabbcc");
  assert.equal(labelColorHex("#AABBCCDD"), "#aabbcc");
  assert.equal(labelColorHex("#aabbcc"), "#aabbcc");
});

test("hex normalization rejects unsupported lengths", () => {
  assert.equal(labelColorHex("#abcd"), null);
  assert.equal(labelColorHex("#abcde"), null);
  assert.equal(labelColorHex("#abcdefa"), null);
  assert.equal(labelColorHex("#gggggg"), null);
});

test("empty, null and unknown inputs yield no styling", () => {
  for (const value of ["", "   ", null, undefined, "not-a-real-color", "#12"]) {
    for (const scheme of SCHEMES) {
      assert.equal(labelColorHex(value), null);
      assert.deepEqual(labelStyle(value, scheme), {});
    }
  }
});

test("every canonical color produces a complete chip style in both schemes", () => {
  for (const scheme of SCHEMES) {
    for (const [name, hex] of Object.entries(CANONICAL)) {
      const style = labelStyle(name, scheme) as Record<string, string>;
      assert.equal(style.borderColor, hex, `${scheme} ${name} borderColor`);
      assert.equal(style.backgroundColor, `${hex}47`, `${scheme} ${name} backgroundColor`);
      assert.equal(style.boxShadow, `inset 2px 0 0 ${hex}`, `${scheme} ${name} boxShadow`);
      assert.match(style.color, /^#[0-9a-f]{6}$/, `${scheme} ${name} color must be a hex`);
    }
  }
});

test("every canonical chip text meets WCAG AA contrast in both schemes (>= 4.5)", () => {
  for (const scheme of SCHEMES) {
    for (const [name, hex] of Object.entries(CANONICAL)) {
      const style = labelStyle(name, scheme) as Record<string, string>;
      const ratio = contrast(parseRgb(style.color), compositedBackground(hex, scheme));
      assert.ok(
        ratio >= 4.5,
        `${scheme} ${name}: contrast ${ratio.toFixed(3)} < 4.5 (ink ${style.color})`,
      );
    }
  }
});

test("ink moves toward the scheme's contrast pole", () => {
  for (const scheme of SCHEMES) {
    const style = labelStyle("deep-ocean", scheme) as Record<string, string>;
    assert.notEqual(style.color, "#004c70", `${scheme} ink must be adjusted`);
    const ratio = contrast(parseRgb(style.color), compositedBackground("#004c70", scheme));
    assert.ok(ratio >= 4.5, `${scheme}: contrast ${ratio.toFixed(3)} < 4.5`);
  }
});

test("labelStyle is deterministic per scheme", () => {
  for (const scheme of SCHEMES) {
    assert.deepEqual(
      labelStyle("midnight-blue", scheme),
      labelStyle("midnight-blue", scheme),
    );
  }
});

test("bare 6-digit hex (how the SQLite board stores colors) resolves", () => {
  assert.equal(labelColorHex("4f7cff"), "#4f7cff");
  assert.equal(labelColorHex("FBC02D"), "#fbc02d");
  assert.equal(labelColorHex("  00acc1  "), "#00acc1");
});

test("bare 3-digit hex expands to 6 digits", () => {
  assert.equal(labelColorHex("abc"), "#aabbcc");
});

test("bare 8-digit hex strips the alpha channel", () => {
  assert.equal(labelColorHex("AABBCCDD"), "#aabbcc");
});

test("invalid bare hex lengths and characters stay null", () => {
  for (const value of ["abcd", "12345", "abcdefa", "gggggg", "zzz"]) {
    assert.equal(labelColorHex(value), null, `expected ${value} -> null`);
    for (const scheme of SCHEMES) {
      assert.deepEqual(labelStyle(value, scheme), {});
    }
  }
});

test("bare hex and #-prefixed hex produce identical chip styles", () => {
  for (const scheme of SCHEMES) {
    const bare = labelStyle("4f7cff", scheme) as Record<string, string>;
    assert.deepEqual(bare, labelStyle("#4f7cff", scheme));
    assert.equal(bare.borderColor, "#4f7cff");
    assert.equal(bare.backgroundColor, "#4f7cff47");
    assert.equal(bare.boxShadow, "inset 2px 0 0 #4f7cff");
    assert.match(bare.color, /^#[0-9a-f]{6}$/);
  }
});

test("every real live board color renders a non-empty chip style", () => {
  const live = [
    "4f7cff",
    "fbc02d",
    "43a047",
    "7e57c2",
    "ad1457",
    "9e9e9e",
    "00acc1",
    "ff9800",
    "4caf50",
  ];
  for (const scheme of SCHEMES) {
    for (const value of live) {
      const style = labelStyle(value, scheme) as Record<string, string>;
      assert.notDeepEqual(style, {}, `${scheme} ${value} must produce styling`);
      assert.equal(style.borderColor, `#${value}`, `${scheme} ${value} borderColor`);
    }
  }
});

test("bare-hex chips meet WCAG AA contrast in both schemes (>= 4.5)", () => {
  for (const scheme of SCHEMES) {
    for (const value of ["fbc02d", "7e57c2"]) {
      const style = labelStyle(value, scheme) as Record<string, string>;
      const ratio = contrast(
        parseRgb(style.color),
        compositedBackground(style.borderColor, scheme),
      );
      assert.ok(
        ratio >= 4.5,
        `${scheme} ${value}: contrast ${ratio.toFixed(3)} < 4.5 (ink ${style.color})`,
      );
    }
  }
});
