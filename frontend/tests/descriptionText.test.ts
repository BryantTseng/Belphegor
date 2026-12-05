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

test("markdown images flatten to their alt text", () => {
  assert.equal(cardDescriptionText("![screenshot](/api/kanban/attachment?id=1)"), "screenshot");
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
