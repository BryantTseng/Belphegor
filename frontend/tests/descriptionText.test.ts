import test from "node:test";
import assert from "node:assert/strict";

import { cardDescriptionText } from "../src/utils.ts";

test("plain text passes through unchanged", () => {
  assert.equal(cardDescriptionText("Ship the native board"), "Ship the native board");
});

test("hidden session tags are stripped", () => {
  assert.equal(
    cardDescriptionText("Investigate the tile layout\n\n<!-- agy-session:0123-abcd -->"),
    "Investigate the tile layout",
  );
});

test("markdown links flatten to their label", () => {
  assert.equal(cardDescriptionText("See [the docs](https://example.com/docs) first"), "See the docs first");
});

test("attachment markdown is removed from the card face", () => {
  assert.equal(cardDescriptionText("![screenshot](/api/kanban/attachment?id=1)"), "");
  assert.equal(cardDescriptionText("[notes.pdf](/api/kanban/attachment?id=2)"), "");
  assert.equal(
    cardDescriptionText(
      "Fix the tile\n\n![shot](/api/kanban/attachment?id=3&inline=1)\n[notes.pdf](/api/kanban/attachment?id=4)",
    ),
    "Fix the tile",
  );
  assert.equal(
    cardDescriptionText("![a](/api/kanban/attachment?id=5)\n\n[b](/api/kanban/attachment?id=6)"),
    "",
  );
});

test("non-attachment images still flatten to their alt text", () => {
  assert.equal(cardDescriptionText("![diagram](https://example.com/x.png)"), "diagram");
});

test("mixed text around an attachment keeps the text and drops the filename", () => {
  assert.equal(
    cardDescriptionText("See the screenshot ![screenshot](/api/kanban/attachment?id=7)"),
    "See the screenshot",
  );
  assert.equal(
    cardDescriptionText("![screenshot](/api/kanban/attachment?id=8)\nShip the tile"),
    "Ship the tile",
  );
});

test("bold, inline code and headings are flattened", () => {
  assert.equal(cardDescriptionText("## Notes on **big** `changes`"), "Notes on big changes");
});

test("fenced code blocks keep their inner text and drop the fences", () => {
  assert.equal(cardDescriptionText("```bash\nmake test\n```"), "make test");
});

test("list and blockquote markers are normalized away", () => {
  assert.equal(cardDescriptionText("> quoted\n\n- first\n- second"), "quoted\n\nfirst\nsecond");
});

test("missing descriptions are empty strings", () => {
  assert.equal(cardDescriptionText(null), "");
  assert.equal(cardDescriptionText(undefined), "");
  assert.equal(cardDescriptionText(""), "");
});

test("whitespace-only descriptions are empty strings", () => {
  assert.equal(cardDescriptionText("   \n\t  "), "");
});

test("identifiers and snake_case survive verbatim", () => {
  assert.equal(cardDescriptionText("KB_TRIGGER_LABEL"), "KB_TRIGGER_LABEL");
  assert.equal(cardDescriptionText("snake_case"), "snake_case");
  assert.equal(cardDescriptionText("__init__"), "__init__");
  assert.equal(
    cardDescriptionText("tests/test_frontend_tile_description.py"),
    "tests/test_frontend_tile_description.py",
  );
});

test("globs and URLs keep their underscores and asterisks", () => {
  assert.equal(cardDescriptionText("src/**/*.ts"), "src/**/*.ts");
  assert.equal(
    cardDescriptionText("https://example.com/a_b_c?x=1_2"),
    "https://example.com/a_b_c?x=1_2",
  );
});

test("fenced code keeps markdown characters verbatim", () => {
  assert.equal(cardDescriptionText("```\n**not bold**\n```"), "**not bold**");
});

test("inline code keeps markdown characters verbatim", () => {
  assert.equal(cardDescriptionText("use `a_b * c` here"), "use a_b * c here");
});

test("a real session footer is stripped only at the end", () => {
  assert.equal(
    cardDescriptionText("Fix the tile\n\n<!-- agy-session:abc -->"),
    "Fix the tile",
  );
  assert.equal(
    cardDescriptionText("before <!-- agy-session:abc --> still"),
    "before <!-- agy-session:abc --> still",
  );
});

test("bold and italic still flatten at word boundaries", () => {
  assert.equal(cardDescriptionText("a **bold** and *italic* word"), "a bold and italic word");
});
