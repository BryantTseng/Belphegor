import test from "node:test";
import assert from "node:assert/strict";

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

const CARD_BG: [number, number, number] = [0x16, 0x1b, 0x22];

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

/** 28% label hex composited over the card background (#161b22). */
function compositedBackground(hex: string): [number, number, number] {
  const rgb = parseRgb(hex);
  return [
    0.28 * rgb[0] + 0.72 * CARD_BG[0],
    0.28 * rgb[1] + 0.72 * CARD_BG[1],
    0.28 * rgb[2] + 0.72 * CARD_BG[2],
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
    assert.equal(labelColorHex(value), null);
    assert.deepEqual(labelStyle(value), {});
  }
});

test("every canonical color produces a complete chip style", () => {
  for (const [name, hex] of Object.entries(CANONICAL)) {
    const style = labelStyle(name) as Record<string, string>;
    assert.equal(style.borderColor, hex, `${name} borderColor`);
    assert.equal(style.backgroundColor, `${hex}47`, `${name} backgroundColor`);
    assert.equal(style.boxShadow, `inset 2px 0 0 ${hex}`, `${name} boxShadow`);
    assert.match(style.color, /^#[0-9a-f]{6}$/, `${name} color must be a hex`);
  }
});

test("every canonical chip text meets WCAG AA contrast (>= 4.5)", () => {
  for (const [name, hex] of Object.entries(CANONICAL)) {
    const style = labelStyle(name) as Record<string, string>;
    const ratio = contrast(parseRgb(style.color), compositedBackground(hex));
    assert.ok(
      ratio >= 4.5,
      `${name}: contrast ${ratio.toFixed(3)} < 4.5 (ink ${style.color})`,
    );
  }
});

test("dark colors get lightened text ink", () => {
  const style = labelStyle("deep-ocean") as Record<string, string>;
  assert.notEqual(style.color, "#004c70");
  const ratio = contrast(parseRgb(style.color), compositedBackground("#004c70"));
  assert.ok(ratio >= 4.5);
});

test("labelStyle is deterministic", () => {
  assert.deepEqual(labelStyle("midnight-blue"), labelStyle("midnight-blue"));
});
