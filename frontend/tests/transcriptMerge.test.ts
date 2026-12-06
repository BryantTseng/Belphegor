import test from "node:test";
import assert from "node:assert/strict";

import { mergeTranscriptEntries } from "../src/utils.ts";
import type { TranscriptEntry } from "../src/types.ts";

function entry(seq: number, text: string, extra: Partial<TranscriptEntry> = {}): TranscriptEntry {
  return { seq, text, ...extra };
}

test("upsert replaces text for an existing seq and returns ascending order", () => {
  const previous = [entry(1, "one"), entry(2, "two"), entry(3, "three")];
  const incoming = [entry(2, "two grew much longer")];

  const merged = mergeTranscriptEntries(previous, incoming);

  assert.deepEqual(
    merged.map((row) => [row.seq, row.text]),
    [
      [1, "one"],
      [2, "two grew much longer"],
      [3, "three"],
    ],
  );
});

test("appends a new seq at the end", () => {
  const previous = [entry(1, "one"), entry(2, "two")];
  const incoming = [entry(3, "three")];

  const merged = mergeTranscriptEntries(previous, incoming);

  assert.equal(merged.length, 3);
  assert.deepEqual(
    merged.map((row) => row.seq),
    [1, 2, 3],
  );
  assert.equal(merged[2]?.text, "three");
});

test("returns the SAME array reference when incoming is empty", () => {
  const previous = [entry(1, "one")];

  const merged = mergeTranscriptEntries(previous, []);

  assert.equal(merged, previous);
});

test("returns the SAME array reference when incoming is identical (no-op)", () => {
  const previous = [entry(1, "one", { status: "running", ts: "2026-01-01T00:00:00Z" })];

  const merged = mergeTranscriptEntries(previous, [
    entry(1, "one", { status: "running", ts: "2026-01-01T00:00:00Z" }),
  ]);

  assert.equal(merged, previous);
});

test("updates the oldest entry without reordering", () => {
  const previous = [entry(1, "oldest"), entry(2, "middle"), entry(3, "newest")];
  const incoming = [entry(1, "oldest now has more text")];

  const merged = mergeTranscriptEntries(previous, incoming);

  assert.deepEqual(
    merged.map((row) => row.seq),
    [1, 2, 3],
  );
  assert.equal(merged[0]?.text, "oldest now has more text");
  assert.notEqual(merged, previous);
});

test("dedupes duplicate seqs inside one incoming batch (last wins)", () => {
  const previous = [entry(1, "one")];
  const incoming = [entry(2, "first draft"), entry(2, "final text")];

  const merged = mergeTranscriptEntries(previous, incoming);

  assert.deepEqual(
    merged.map((row) => [row.seq, row.text]),
    [
      [1, "one"],
      [2, "final text"],
    ],
  );
});

test("does not mutate either input array", () => {
  const previous = [entry(1, "one")];
  const incoming = [entry(1, "one changed"), entry(2, "two")];
  const previousSnapshot = previous.map((row) => ({ ...row }));
  const incomingSnapshot = incoming.map((row) => ({ ...row }));

  mergeTranscriptEntries(previous, incoming);

  assert.deepEqual(previous, previousSnapshot);
  assert.deepEqual(incoming, incomingSnapshot);
});

test("upserts by key and replaces the entry in place", () => {
  const previous = [
    entry(1, "one", { key: "a" }),
    entry(2, "two", { key: "b" }),
    entry(3, "three", { key: "c" }),
  ];
  const incoming = [entry(2, "two grew much longer", { key: "b", live: true })];

  const merged = mergeTranscriptEntries(previous, incoming);

  assert.deepEqual(
    merged.map((row) => [row.seq, row.key, row.text]),
    [
      [1, "a", "one"],
      [2, "b", "two grew much longer"],
      [3, "c", "three"],
    ],
  );
  assert.notEqual(merged[1], previous[1]);
});

test("key identity wins over a changed seq and keeps seq order", () => {
  const previous = [
    entry(1, "one", { key: "a" }),
    entry(2, "two", { key: "b" }),
    entry(3, "three", { key: "c" }),
  ];
  const incoming = [entry(5, "two relocated", { key: "b" })];

  const merged = mergeTranscriptEntries(previous, incoming);

  assert.deepEqual(
    merged.map((row) => [row.seq, row.key, row.text]),
    [
      [1, "a", "one"],
      [3, "c", "three"],
      [5, "b", "two relocated"],
    ],
  );
});

test("falls back to seq upsert when the incoming entry has no key", () => {
  const previous = [entry(1, "one", { key: "a" }), entry(2, "two", { key: "b" })];

  const merged = mergeTranscriptEntries(previous, [entry(2, "two updated")]);

  assert.equal(merged.length, 2);
  assert.equal(merged[1]?.seq, 2);
  assert.equal(merged[1]?.text, "two updated");
  assert.equal(merged[1]?.key, undefined);
});

test("merges a mixed keyed and unkeyed batch with stable identity", () => {
  const previous = [entry(1, "one", { key: "a" }), entry(2, "two")];
  const incoming = [
    entry(1, "one grew", { key: "a", live: true }),
    entry(2, "two grew"),
    entry(3, "three", { key: "c" }),
  ];

  const merged = mergeTranscriptEntries(previous, incoming);

  assert.deepEqual(
    merged.map((row) => [row.seq, row.text]),
    [
      [1, "one grew"],
      [2, "two grew"],
      [3, "three"],
    ],
  );
});
