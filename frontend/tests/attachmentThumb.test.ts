import test from "node:test";
import assert from "node:assert/strict";

import { attachmentThumbUrl, isImageAttachment } from "../src/utils.ts";

test("relative attachment URLs gain an inline=1 query param", () => {
  assert.equal(
    attachmentThumbUrl("/api/kanban/attachment?id=abc"),
    "/api/kanban/attachment?id=abc&inline=1",
  );
});

test("absolute http(s) attachment URLs gain an inline=1 query param", () => {
  assert.equal(
    attachmentThumbUrl("https://files.example.test/shot.png"),
    "https://files.example.test/shot.png?inline=1",
  );
  assert.equal(
    attachmentThumbUrl("https://files.example.test/shot.png?size=large"),
    "https://files.example.test/shot.png?size=large&inline=1",
  );
});

test("URLs that already carry an inline param are returned unchanged", () => {
  assert.equal(
    attachmentThumbUrl("/api/kanban/attachment?id=abc&inline=1"),
    "/api/kanban/attachment?id=abc&inline=1",
  );
  assert.equal(
    attachmentThumbUrl("https://files.example.test/shot.png?inline=0"),
    "https://files.example.test/shot.png?inline=0",
  );
});

test("unsafe or empty URLs are rejected", () => {
  assert.equal(attachmentThumbUrl("javascript:alert(1)"), null);
  assert.equal(attachmentThumbUrl("data:image/png;base64,AAAA"), null);
  assert.equal(attachmentThumbUrl("//evil.example.test/shot.png"), null);
  assert.equal(attachmentThumbUrl(""), null);
  assert.equal(attachmentThumbUrl(null), null);
  assert.equal(attachmentThumbUrl(undefined), null);
});

test("isImageAttachment trusts the is_image flag", () => {
  assert.equal(isImageAttachment({ name: "notes.bin", is_image: true }), true);
  assert.equal(isImageAttachment({ name: null, is_image: true }), true);
});

test("isImageAttachment falls back to raster file extensions", () => {
  assert.equal(isImageAttachment({ name: "screenshot.PNG" }), true);
  assert.equal(isImageAttachment({ name: "photo.jpeg" }), true);
  assert.equal(isImageAttachment({ name: "motion.gif" }), true);
});

test("isImageAttachment rejects non-images and SVG downloads", () => {
  assert.equal(isImageAttachment({ name: "report.pdf" }), false);
  assert.equal(isImageAttachment({ name: "diagram.svg" }), false);
  assert.equal(isImageAttachment({ name: "README" }), false);
  assert.equal(isImageAttachment({ name: null }), false);
});
