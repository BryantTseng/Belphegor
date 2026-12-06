import test from "node:test";
import assert from "node:assert/strict";

import { transcriptStreamUrl } from "../src/api.ts";
import {
  isStreamingEntry,
  transcriptEntryKey,
  upsertEntry,
} from "../src/utils.ts";
import type { TranscriptEntry } from "../src/types.ts";

function entry(seq: number, text: string, extra: Partial<TranscriptEntry> = {}): TranscriptEntry {
  return { seq, text, ...extra };
}

test("upsertEntry replaces a growing keyed entry in place without mutation", () => {
  const previous = [
    entry(1, "one", { key: "reasoning-1" }),
    entry(2, "two", { key: "reasoning-2" }),
    entry(3, "three", { key: "reasoning-3" }),
  ];
  const previousSnapshot = previous.map((row) => ({ ...row }));
  const incoming = entry(2, "two grew much longer", { key: "reasoning-2", live: true });

  const merged = upsertEntry(previous, incoming);

  assert.deepEqual(
    merged.map((row) => [row.seq, row.key, row.text]),
    [
      [1, "reasoning-1", "one"],
      [2, "reasoning-2", "two grew much longer"],
      [3, "reasoning-3", "three"],
    ],
  );
  assert.notEqual(merged, previous);
  assert.deepEqual(previous, previousSnapshot);
});

test("upsertEntry appends a new keyed entry in seq order", () => {
  const previous = [entry(1, "one", { key: "a" }), entry(3, "three", { key: "c" })];

  const merged = upsertEntry(previous, entry(2, "two", { key: "b" }));

  assert.deepEqual(
    merged.map((row) => [row.seq, row.key]),
    [
      [1, "a"],
      [2, "b"],
      [3, "c"],
    ],
  );
});

test("upsertEntry keeps the same array reference when nothing changed", () => {
  const previous = [entry(1, "one", { key: "a", live: true })];

  const merged = upsertEntry(previous, entry(1, "one", { key: "a", live: true }));

  assert.equal(merged, previous);
});

test("upsertEntry leaves the input array untouched", () => {
  const previous = [entry(1, "one", { key: "a" })];
  const incoming = entry(1, "one changed", { key: "a" });

  upsertEntry(previous, incoming);

  assert.deepEqual(previous, [entry(1, "one", { key: "a" })]);
});

test("transcriptEntryKey prefers the streamed key and falls back to seq", () => {
  assert.equal(transcriptEntryKey(entry(4, "text")), "s:4");
  assert.equal(transcriptEntryKey(entry(4, "text", { key: "abc" })), "k:abc");
  assert.equal(transcriptEntryKey(entry(4, "text", { key: "" })), "s:4");
});

test("isStreamingEntry is true only for live, unfinished entries", () => {
  assert.equal(isStreamingEntry(entry(1, "x", { live: true }), false), true);
  assert.equal(isStreamingEntry(entry(1, "x", { live: true, done: true }), true), false);
  assert.equal(isStreamingEntry(entry(1, "x", { live: false }), true), false);
  assert.equal(isStreamingEntry(entry(1, "x", { done: false }), true), true);
  assert.equal(isStreamingEntry(entry(1, "x"), false), false);
});

test("transcriptStreamUrl builds the SSE endpoint with defaults", () => {
  assert.equal(
    transcriptStreamUrl("card-1", "node-2"),
    "/api/kanban/transcript/stream?card_id=card-1&node_id=node-2&after=0&limit=200",
  );
});

test("transcriptStreamUrl encodes ids and forwards after/limit", () => {
  const url = transcriptStreamUrl("card 1", "node/2", 7, 50);

  assert.equal(url.startsWith("/api/kanban/transcript/stream?"), true);
  assert.equal(url.includes("card_id=card+1"), true);
  assert.equal(url.includes("node_id=node%2F2"), true);
  assert.equal(url.includes("after=7"), true);
  assert.equal(url.includes("limit=50"), true);
});
