import test from "node:test";
import assert from "node:assert/strict";

import { cardAttachmentCount } from "../src/utils.ts";

test("missing or blank descriptions have no attachments", () => {
  assert.equal(cardAttachmentCount(null), 0);
  assert.equal(cardAttachmentCount(undefined), 0);
  assert.equal(cardAttachmentCount(""), 0);
  assert.equal(cardAttachmentCount("   \n\t "), 0);
});

test("plain text has no attachments", () => {
  assert.equal(cardAttachmentCount("Ship the native board"), 0);
});

test("a single attachment image counts once", () => {
  assert.equal(
    cardAttachmentCount("![shot](/api/kanban/attachment?id=1&inline=1)"),
    1,
  );
});

test("two distinct attachments count twice", () => {
  assert.equal(
    cardAttachmentCount(
      "![one](/api/kanban/attachment?id=1&inline=1)\n[two](/api/kanban/attachment?id=2)",
    ),
    2,
  );
});

test("the same id repeated counts once", () => {
  assert.equal(
    cardAttachmentCount(
      "[one](/api/kanban/attachment?id=abc)\n![one again](/api/kanban/attachment?id=abc&inline=1)",
    ),
    1,
  );
});

test("inline=1 does not change the count", () => {
  assert.equal(
    cardAttachmentCount("![shot](/api/kanban/attachment?id=abc&inline=1)"),
    1,
  );
  assert.equal(cardAttachmentCount("![shot](/api/kanban/attachment?id=abc)"), 1);
});

test("non-attachment URLs are ignored", () => {
  assert.equal(
    cardAttachmentCount("![diagram](https://example.com/x.png)\n[docs](/report?c=1)"),
    0,
  );
});

test("mixed attachment and plain links count only the attachment", () => {
  assert.equal(
    cardAttachmentCount(
      "![shot](/api/kanban/attachment?id=1&inline=1)\n[docs](https://example.com/docs)",
    ),
    1,
  );
});

test("URL-encoded ids stay distinct and are not decoded", () => {
  assert.equal(
    cardAttachmentCount(
      "[a](/api/kanban/attachment?id=a%20b)\n[b](/api/kanban/attachment?id=a+b)",
    ),
    2,
  );
  assert.equal(cardAttachmentCount("[a](/api/kanban/attachment?id=a%20b)"), 1);
});

test("attachment URLs inside fenced or inline code are ignored", () => {
  assert.equal(
    cardAttachmentCount(
      "```\n![coded](/api/kanban/attachment?id=coded)\n```\n![real](/api/kanban/attachment?id=real)",
    ),
    1,
  );
  assert.equal(
    cardAttachmentCount("```\n/api/kanban/attachment?id=coded\n```"),
    0,
  );
  assert.equal(cardAttachmentCount("`/api/kanban/attachment?id=coded`"), 0);
});
