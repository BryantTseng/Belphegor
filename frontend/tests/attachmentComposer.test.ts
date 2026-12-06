import test from "node:test";
import assert from "node:assert/strict";

import {
  collectClipboardFiles,
  insertMarkdownAt,
  isFileDrag,
  uploadMarkdown,
} from "../src/utils.ts";

// The card description editor and the comments composer share the same
// attachment Markdown/URL form and the same clipboard helpers, so the pure
// pieces live in utils.ts and are exercised once here.

interface AttachmentRef {
  id: string;
  name: string;
  is_image?: boolean;
}

const uploadCases: Array<{ name: string; attachment: AttachmentRef; expected: string }> = [
  {
    name: "images become inline markdown images",
    attachment: { id: "att-1", name: "screenshot.png", is_image: true },
    expected: "![screenshot.png](/api/kanban/attachment?id=att-1&inline=1)",
  },
  {
    name: "non-images become plain markdown links",
    attachment: { id: "att-2", name: "report.pdf", is_image: false },
    expected: "[report.pdf](/api/kanban/attachment?id=att-2)",
  },
  {
    name: "attachment ids are URL-encoded",
    attachment: { id: "a b/c?d", name: "shot.png", is_image: true },
    expected: "![shot.png](/api/kanban/attachment?id=a%20b%2Fc%3Fd&inline=1)",
  },
  {
    name: "brackets in the name are flattened so the label stays valid",
    attachment: { id: "att-3", name: "a[b]c.png", is_image: false },
    expected: "[a_b_c.png](/api/kanban/attachment?id=att-3)",
  },
  {
    name: "a whitespace-only name falls back to attachment",
    attachment: { id: "att-4", name: "   ", is_image: false },
    expected: "[attachment](/api/kanban/attachment?id=att-4)",
  },
  {
    name: "an empty image name falls back to attachment",
    attachment: { id: "att-5", name: "", is_image: true },
    expected: "![attachment](/api/kanban/attachment?id=att-5&inline=1)",
  },
];

for (const { name, attachment, expected } of uploadCases) {
  test(`uploadMarkdown: ${name}`, () => {
    assert.equal(uploadMarkdown(attachment), expected);
  });
}

interface InsertCase {
  name: string;
  value: string;
  markdown: string;
  start: number;
  end?: number;
  expected: string;
  // Prefix of the resulting value that ends at the caret. Two entries allow
  // for the caret sitting either before or after an inserted trailing newline.
  caretPrefixes: string[];
}

const markdown = "![shot](/x)";

const insertCases: InsertCase[] = [
  {
    name: "into an empty string inserts just the markdown",
    value: "",
    markdown,
    start: 0,
    expected: markdown,
    caretPrefixes: [markdown],
  },
  {
    name: "at the end of existing text prepends a newline separator",
    value: "hello",
    markdown,
    start: 5,
    expected: `hello\n${markdown}`,
    caretPrefixes: [`hello\n${markdown}`],
  },
  {
    name: "at the start of trailing text appends a newline separator",
    value: "world",
    markdown,
    start: 0,
    expected: `${markdown}\nworld`,
    caretPrefixes: [markdown, `${markdown}\n`],
  },
  {
    name: "between two text runs adds both separators",
    value: "beforeafter",
    markdown,
    start: 6,
    expected: `before\n${markdown}\nafter`,
    caretPrefixes: [`before\n${markdown}`, `before\n${markdown}\n`],
  },
  {
    name: "a non-empty selection is replaced",
    value: "intro\nold\noutro",
    markdown: "[doc](/x)",
    start: 6,
    end: 9,
    expected: "intro\n[doc](/x)\noutro",
    caretPrefixes: ["intro\n[doc](/x)"],
  },
];

for (const { name, value, markdown: md, start, end, expected, caretPrefixes } of insertCases) {
  test(`insertMarkdownAt: ${name}`, () => {
    const result = insertMarkdownAt(value, md, start, end);
    assert.equal(result.value, expected);
    const prefix = result.value.slice(0, result.caret);
    assert.ok(
      caretPrefixes.includes(prefix),
      `caret ${result.caret} produced prefix ${JSON.stringify(prefix)}; expected one of ${caretPrefixes
        .map((candidate) => JSON.stringify(candidate))
        .join(", ")}`,
    );
    // The caret must land after the markdown, never before it.
    assert.ok(prefix.includes(md), `caret ${result.caret} landed before the inserted markdown`);
  });
}

const fileA = { name: "a.png" } as unknown as File;
const fileB = { name: "b.txt" } as unknown as File;

test("collectClipboardFiles: returns clipboard.files when present", () => {
  const clipboard = { files: [fileA, fileB] } as unknown as DataTransfer;
  assert.deepEqual(collectClipboardFiles(clipboard), [fileA, fileB]);
});

test("collectClipboardFiles: falls back to file items, skipping nulls and text", () => {
  const item = (kind: string, file: File | null) => ({ kind, getAsFile: () => file });
  const clipboard = {
    files: [],
    items: [item("file", fileA), item("string", null), item("file", fileB), item("file", null)],
  } as unknown as DataTransfer;
  assert.deepEqual(collectClipboardFiles(clipboard), [fileA, fileB]);
});

test("collectClipboardFiles: returns an empty array for null or empty clipboards", () => {
  assert.deepEqual(collectClipboardFiles(null), []);
  assert.deepEqual(collectClipboardFiles({ files: [], items: [] } as unknown as DataTransfer), []);
});

const dragCases: Array<{ name: string; types: readonly string[] | undefined; expected: boolean }> = [
  { name: "file drags are detected", types: ["Files"], expected: true },
  {
    name: "mixed drags that include Files are file drags",
    types: ["text/plain", "Files"],
    expected: true,
  },
  { name: "empty type lists are not file drags", types: [], expected: false },
  { name: "text-only drags are not file drags", types: ["text/plain"], expected: false },
  { name: "missing type lists are not file drags", types: undefined, expected: false },
];

for (const { name, types, expected } of dragCases) {
  test(`isFileDrag: ${name}`, () => {
    assert.equal(isFileDrag(types), expected);
  });
}
