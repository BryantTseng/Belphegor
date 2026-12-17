import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { SyntheticEvent } from "react";
import { useQuery } from "@tanstack/react-query";
import { useVirtualizer } from "@tanstack/react-virtual";
import { getTranscript, queryKeys, transcriptStreamUrl } from "./api";
import type { ActivityNode, TranscriptEntry, TranscriptResponse } from "./types";
import type { RunBadge } from "./runLabel";
import { useNow } from "./hooks";
import { EmptyState, Skeleton } from "./components/Shared";
import {
  fmtTime,
  isAtScrollBottom,
  isNodeLive,
  isStreamingEntry,
  mergeTranscriptEntries,
  transcriptEntryKey,
  upsertEntry,
} from "./utils";

/** Parse an SSE payload without letting malformed frames break the panel. */
function parseEventData<T>(raw: unknown): T | null {
  if (typeof raw !== "string" || !raw) return null;
  try {
    return JSON.parse(raw) as T;
  } catch {
    return null;
  }
}

interface Session {
  key: string;
  cursor: number;
  lastSeq: number;
  /** Millisecond update watermark for incremental polls (0 = unset). */
  updated: number;
}

/** A transcript page plus the one-shot per-mount baseline marker. */
type TranscriptPage = TranscriptResponse & { baseline?: boolean };

export type TranscriptVariant = "panel" | "preview";

export function Transcript({
  cardId,
  node,
  boardId: _boardId,
  variant = "panel",
  runBadge = null,
}: {
  cardId: string;
  node: ActivityNode | null;
  boardId?: string | null;
  variant?: TranscriptVariant;
  /** Run attribution chip shown in the header (Agents view only). */
  runBadge?: RunBadge | null;
}) {
  void _boardId;
  if (!node) {
    return (
      <div className="kb-transcript">
        <EmptyState>Select a run or subagent to view its transcript.</EmptyState>
      </div>
    );
  }
  return (
    <TranscriptView
      key={`${cardId}:${node.id}`}
      cardId={cardId}
      node={node}
      variant={variant}
      runBadge={runBadge}
    />
  );
}

function TranscriptView({
  cardId,
  node,
  variant,
  runBadge = null,
}: {
  cardId: string;
  node: ActivityNode;
  variant: TranscriptVariant;
  runBadge?: RunBadge | null;
}) {
  const preview = variant === "preview";
  const scrollRef = useRef<HTMLDivElement>(null);
  // Set while an auto-scroll is in flight so its scroll events don't pause follow.
  const programmaticScrollRef = useRef(false);
  const [following, setFollowing] = useState(true);
  const [entries, setEntries] = useState<TranscriptEntry[]>([]);
  const [done, setDone] = useState(false);
  const [available, setAvailable] = useState<boolean | null>(null);
  const [streamConnected, setStreamConnected] = useState(false);
  // Read by the refetchInterval callback, which must not re-subscribe.
  const streamConnectedRef = useRef(false);
  const live = isNodeLive(node);
  const now = useNow(live);
  // Every mount issues one baseline request that rebuilds local state from
  // scratch, so a cached incremental response cannot hide older history.
  const baselinePendingRef = useRef(true);
  const baselineAppliedRef = useRef(false);

  // Cursor/seq state is scoped to this node (the parent keys the component).
  const session = useMemo<Session>(
    () => ({ key: `${cardId}:${node.id}`, cursor: 0, lastSeq: -1, updated: 0 }),
    [cardId, node.id],
  );

  const transcriptQuery = useQuery({
    queryKey: [...queryKeys.transcript(cardId, node.id), variant],
    queryFn: async ({ signal }): Promise<TranscriptPage> => {
      // The first request of this mount establishes a baseline. The preview
      // opens on the newest page; the panel walks forward across every page so
      // it has full history and can still scroll to the newest entry.
      const baseline = baselinePendingRef.current;
      baselinePendingRef.current = false;
      // Baselines always start from scratch; only incremental polls carry the
      // update watermark so the backend can re-deliver in-place streamed parts.
      const updatedAfter =
        baseline || session.updated <= 0 ? undefined : session.updated;
      try {
        if (preview) {
          const response = await getTranscript(
            cardId,
            node.id,
            baseline ? 0 : session.cursor,
            500,
            signal,
            baseline,
            updatedAfter,
          );
          return { ...response, baseline };
        }
        if (!baseline) {
          const response = await getTranscript(
            cardId,
            node.id,
            session.cursor,
            200,
            signal,
            false,
            updatedAfter,
          );
          return { ...response, baseline };
        }
        let after = 0;
        let watermark = 0;
        let result: TranscriptResponse | null = null;
        const combined: TranscriptEntry[] = [];
        for (let page = 0; page < 20; page += 1) {
          result = await getTranscript(cardId, node.id, after, 500, signal);
          combined.push(...(result.entries ?? []));
          watermark = Math.max(watermark, result.next_updated_at ?? 0);
          const next = result.next_cursor;
          if (result.done || typeof next !== "number" || next <= after) break;
          after = next;
        }
        if (!result) throw new Error("Transcript unavailable");
        return {
          ...result,
          entries: combined,
          baseline,
          next_updated_at: watermark || null,
        };
      } catch (error) {
        // A failed baseline must stay a baseline so React Query's retry walks
        // the full history (panel) / re-opens on the newest tail (preview).
        if (baseline) baselinePendingRef.current = true;
        throw error;
      }
    },
    enabled: node.has_transcript !== false,
    // A remount must not be served from a cached incremental page.
    refetchOnMount: "always",
    refetchInterval: (query) => {
      const data = query.state.data;
      // Tail responses are marked done even while the node is live,
      // so only stop polling once the node is finished AND the transcript is.
      if (!live && data?.done) return false;
      // SSE owns the live updates; polling resumes from the stream's error
      // handler (which refetches once and re-evaluates this interval).
      if (streamConnectedRef.current) return false;
      // A just-finished node still gets a final poll for its trailing entries.
      return live ? 2_000 : 5_000;
    },
  });

  const data = transcriptQuery.data;
  const refetchTranscriptRef = useRef(transcriptQuery.refetch);
  useEffect(() => {
    refetchTranscriptRef.current = transcriptQuery.refetch;
  }, [transcriptQuery.refetch]);

  // Live nodes stream over SSE. Snapshots merge into local history (upsert by
  // key/seq), entry frames upsert by key, and `done` closes the stream and
  // re-reads canonical rows exactly once.
  useEffect(() => {
    if (!live || node.has_transcript === false || typeof EventSource === "undefined") {
      return;
    }
    let closed = false;
    let canonicalRefetched = false;
    const source = new EventSource(transcriptStreamUrl(cardId, node.id, 0, 200));

    const setConnected = (value: boolean) => {
      if (streamConnectedRef.current === value) return;
      streamConnectedRef.current = value;
      setStreamConnected(value);
    };

    const close = () => {
      if (closed) return;
      closed = true;
      source.close();
    };

    const refetchCanonical = () => {
      if (canonicalRefetched) return;
      canonicalRefetched = true;
      // Force the next response to be a full baseline that replaces the
      // streamed live parts with the finalized database rows.
      baselinePendingRef.current = true;
      baselineAppliedRef.current = false;
      void refetchTranscriptRef.current();
    };

    const finish = () => {
      setDone(true);
      close();
      setConnected(false);
      refetchCanonical();
    };

    const onSnapshot = (event: Event) => {
      if (closed) return;
      const payload = parseEventData<TranscriptResponse>((event as MessageEvent).data);
      if (!payload) return;
      setConnected(true);
      setAvailable(payload.available ?? true);
      const rows = payload.entries ?? [];
      // A snapshot is only the current tail page, so UPSERT it into whatever
      // history the panel already loaded instead of replacing it (which would
      // drop older entries). On first mount `previous` is empty, so this still
      // seeds the panel with the page exactly like a replace would.
      setEntries((previous) => mergeTranscriptEntries(previous, rows));
      const last = rows[rows.length - 1];
      if (last) session.lastSeq = Math.max(session.lastSeq, last.seq);
      const next = payload.next_cursor;
      if (typeof next === "number" && next > session.cursor) session.cursor = next;
      session.updated = Math.max(session.updated, payload.next_updated_at ?? 0);
      if (payload.done) {
        finish();
        return;
      }
      setDone(false);
    };

    const onEntry = (event: Event) => {
      if (closed) return;
      const payload = parseEventData<{ entry?: TranscriptEntry }>(
        (event as MessageEvent).data,
      );
      const entry = payload?.entry;
      if (!entry) return;
      setConnected(true);
      setEntries((previous) => upsertEntry(previous, entry));
      if (entry.seq > session.lastSeq) session.lastSeq = entry.seq;
      if (session.lastSeq + 1 > session.cursor) session.cursor = session.lastSeq + 1;
      if (entry.done) setDone(true);
    };

    const onDone = () => {
      if (closed) return;
      finish();
    };

    const onError = () => {
      if (closed) return;
      // EventSource would otherwise retry forever; close it and let the JSON
      // poll (restored by the baseline refetch below) take over. A full
      // baseline also re-delivers any in-place parts streamed so far.
      close();
      setConnected(false);
      refetchCanonical();
    };

    const onOpen = () => {
      if (closed) return;
      setConnected(true);
    };

    source.addEventListener("snapshot", onSnapshot);
    source.addEventListener("entry", onEntry);
    source.addEventListener("done", onDone);
    source.addEventListener("open", onOpen);
    source.addEventListener("error", onError);

    return () => {
      close();
      streamConnectedRef.current = false;
      setStreamConnected(false);
    };
  }, [live, cardId, node.id, node.has_transcript, session]);

  useEffect(() => {
    if (!data) return;
    setAvailable(data.available ?? true);
    setDone(!!data.done);

    if (data.baseline && !baselineAppliedRef.current) {
      // Replace (rather than merge) local history with the baseline page so
      // stale session state from a previous mount can never filter it out.
      baselineAppliedRef.current = true;
      const seen = new Set<number>();
      const baselineEntries = [...(data.entries ?? [])]
        .sort((a, b) => a.seq - b.seq)
        .filter((entry) => {
          if (seen.has(entry.seq)) return false;
          seen.add(entry.seq);
          return true;
        });
      session.lastSeq =
        baselineEntries.length > 0 ? baselineEntries[baselineEntries.length - 1].seq : -1;
      setEntries(baselineEntries);
      session.updated = data.next_updated_at ?? 0;
      const next = data.next_cursor;
      if (typeof next === "number") session.cursor = next;
      else session.cursor = session.lastSeq + 1;
      return;
    }

    // OpenCode streams parts in place, so re-delivered rows must UPSERT by seq
    // rather than being filtered out as already-seen.
    const incoming = data.entries ?? [];
    setEntries((previous) => mergeTranscriptEntries(previous, incoming));
    if (incoming.length > 0) {
      session.lastSeq = incoming.reduce(
        (max, entry) => Math.max(max, entry.seq),
        session.lastSeq,
      );
    }
    const next = data.next_cursor;
    if (typeof next === "number" && next > session.cursor) session.cursor = next;
    session.updated = Math.max(session.updated, data.next_updated_at ?? 0);
  }, [data, session]);

  const virtualizer = useVirtualizer({
    count: entries.length,
    getScrollElement: () => scrollRef.current,
    estimateSize: () => 72,
    overscan: 10,
    // Streamed rows keep their `key` as text grows, so the virtualizer does not
    // remount (or discard measurements for) the entry being written.
    getItemKey: (index) => {
      const entry = entries[index];
      return entry ? transcriptEntryKey(entry) : `i:${index}`;
    },
  });

  const scrollToLatest = useCallback(() => {
    if (entries.length === 0) return;
    programmaticScrollRef.current = true;
    virtualizer.scrollToIndex(entries.length - 1, { align: "end" });
  }, [entries.length, virtualizer]);

  // Auto-scroll to the newest row while following. Both the panel and the
  // preview stay pinned to the bottom until the user scrolls up; scrolling
  // back to the bottom resumes following. Streaming grows the last entry
  // without changing the count, so its text length is a follow trigger too.
  const shouldFollow = following;
  const lastEntry = entries.length > 0 ? entries[entries.length - 1] : null;
  const lastEntryLength = lastEntry ? (lastEntry.text ?? lastEntry.summary ?? "").length : 0;
  useEffect(() => {
    if (!shouldFollow || entries.length === 0) return;
    scrollToLatest();
    // Ignore the scroll events this programmatic move emits (two frames is
    // enough for the browser to dispatch them), so follow state isn't flipped.
    // The second scroll call catches rows that grew after measurement.
    let secondFrame = 0;
    const firstFrame = requestAnimationFrame(() => {
      if (shouldFollow) scrollToLatest();
      secondFrame = requestAnimationFrame(() => {
        programmaticScrollRef.current = false;
      });
    });
    return () => {
      cancelAnimationFrame(firstFrame);
      cancelAnimationFrame(secondFrame);
      // Ensure pausing mid-flight (or unmount) never leaves the guard stuck on.
      programmaticScrollRef.current = false;
    };
  }, [entries.length, lastEntryLength, shouldFollow, scrollToLatest]);

  const onScroll = () => {
    if (programmaticScrollRef.current) return;
    const el = scrollRef.current;
    if (!el) return;
    const atBottom = isAtScrollBottom(el);
    setFollowing((previous) => (previous === atBottom ? previous : atBottom));
  };

  const toggleFollow = () => {
    if (following) {
      setFollowing(false);
      return;
    }
    setFollowing(true);
    scrollToLatest();
  };

  const unavailable = node.has_transcript === false || available === false;
  const skills = (node.skills_used ?? []).map((skill) => skill.trim()).filter(Boolean);

  return (
    <div className={preview ? "kb-transcript kb-transcript-preview" : "kb-transcript"}>
      <header className="kb-transcript-head">
        <div>
          <strong>{node.name}</strong>
          <span className="kb-muted kb-small"> · {node.id}</span>
          {runBadge ? (
            <>
              {" "}
              <span
                className="kb-run-chip kb-transcript-run"
                style={{ color: runBadge.color, borderColor: runBadge.color }}
                title={runBadge.title}
              >
                {runBadge.short}
              </span>
              <span className="kb-muted kb-small kb-transcript-run-intent" title={runBadge.intent}>
                {runBadge.intent}
              </span>
            </>
          ) : null}
          {skills.length > 0 ? (
            <span
              className="kb-transcript-skills"
              role="list"
              aria-label={`Skills: ${skills.join(", ")}`}
              title={`Skills: ${skills.join(", ")}`}
            >
              <span className="kb-muted kb-small">Skills:</span>
              {skills.map((skill, index) => (
                <span key={`${skill}:${index}`} className="kb-skill-chip" role="listitem">
                  {skill}
                </span>
              ))}
            </span>
          ) : null}
        </div>
        <div className="kb-transcript-status">
          {preview ? <span className="kb-preview-chip">Preview</span> : null}
          {preview && !following ? <span className="kb-muted kb-small">paused</span> : null}
          {live ? (
            <span className="kb-live-pill">
              <span className="kb-dot kb-dot-live" aria-hidden="true" /> live · {fmtTime(new Date(now).toISOString())}
            </span>
          ) : preview ? null : (
            <span className="kb-muted kb-small">{entries.length} entries</span>
          )}
          {!preview && live && entries.length > 0 ? (
            <button
              type="button"
              className="kb-btn kb-btn-sm kb-follow-btn"
              aria-pressed={following}
              aria-label={
                following
                  ? "Following new transcript entries — click to pause"
                  : "Follow new transcript entries — click to jump to newest"
              }
              title={following ? "Pause auto-scroll" : "Jump to newest and resume following"}
              onClick={toggleFollow}
            >
              {following ? "Following" : "Follow"}
            </button>
          ) : null}
        </div>
      </header>

      <div className="kb-transcript-scroll" ref={scrollRef} onScroll={onScroll} tabIndex={0}>
        {transcriptQuery.isError ? (
          <EmptyState>Transcript unavailable.</EmptyState>
        ) : unavailable ? (
          <EmptyState>Transcript unavailable.</EmptyState>
        ) : transcriptQuery.isLoading && entries.length === 0 ? (
          <Skeleton lines={6} />
        ) : entries.length === 0 ? (
          <EmptyState>{live ? "Waiting for output…" : "No transcript entries."}</EmptyState>
        ) : (
          <div style={{ height: `${virtualizer.getTotalSize()}px`, position: "relative" }}>
            {virtualizer.getVirtualItems().map((virtualRow) => {
              const entry = entries[virtualRow.index];
              if (!entry) return null;
              return (
                <div
                  key={transcriptEntryKey(entry)}
                  data-index={virtualRow.index}
                  ref={virtualizer.measureElement}
                  style={{
                    position: "absolute",
                    top: 0,
                    left: 0,
                    width: "100%",
                    transform: `translateY(${virtualRow.start}px)`,
                  }}
                >
                  <TranscriptRow entry={entry} nodeLive={live} />
                </div>
              );
            })}
          </div>
        )}
      </div>
      {preview ? null : live && !done && !unavailable ? (
        <div className="kb-transcript-foot">
          {streamConnected ? "Streaming…" : "Streaming (polling)…"}
        </div>
      ) : !live && !done && !unavailable && entries.length > 0 ? (
        <div className="kb-transcript-foot">
          <button
            type="button"
            className="kb-btn kb-btn-sm"
            onClick={() => void transcriptQuery.refetch()}
            disabled={transcriptQuery.isFetching}
          >
            {transcriptQuery.isFetching ? "Loading…" : "Load more"}
          </button>
        </div>
      ) : null}
    </div>
  );
}

function TranscriptRow({
  entry,
  nodeLive,
}: {
  entry: TranscriptEntry;
  nodeLive: boolean;
}) {
  const tool = entry.tool;
  const isTool = Boolean(tool) || /tool/i.test(entry.kind ?? "");
  const reasoning = /reason/i.test(entry.kind ?? "");
  const text = entry.text ?? "";
  const summary = entry.summary ?? (text ? text.slice(0, 160) : "");
  const status = entry.status ?? "";
  const streaming = isStreamingEntry(entry, nodeLive);
  // null = follow the automatic open/close; a boolean records an explicit user
  // toggle so finished reasoning can still be expanded and collapsed normally.
  const [userOpen, setUserOpen] = useState<boolean | null>(null);
  const open = userOpen ?? streaming;
  const cursor = streaming ? <span className="kb-cursor" aria-hidden="true" /> : null;

  const onReasoningToggle = (event: SyntheticEvent<HTMLDetailsElement>) => {
    const next = event.currentTarget.open;
    if (next === open) return;
    setUserOpen(next);
  };

  return (
    <div
      className={streaming ? "kb-entry kb-entry-streaming" : "kb-entry"}
      data-kind={entry.kind ?? ""}
      data-live={streaming ? "true" : undefined}
    >
      <div className="kb-entry-meta" title={`#${entry.seq}`}>
        <span className="kb-mono kb-small">{fmtTime(entry.ts)}</span>
        {/* Tool rows name the tool below; a role/kind badge there is noise. */}
        {entry.role && !isTool ? (
          <span className={`kb-badge kb-role-${entry.role}`}>{entry.role}</span>
        ) : null}
        {entry.kind && !isTool && entry.kind !== "text" ? (
          <span className="kb-badge">{entry.kind}</span>
        ) : null}
        {status ? <span className={`kb-badge kb-status-${status.toLowerCase()}`}>{status}</span> : null}
      </div>

      {isTool ? (
        <details className="kb-entry-tool">
          <summary>
            <span className="kb-tool-name">{tool ?? "tool"}</span>
            <span className="kb-entry-summary">{summary}</span>
          </summary>
          <pre>
            {text || summary || "(no output)"}
            {cursor}
          </pre>
        </details>
      ) : reasoning ? (
        <details
          className={
            streaming ? "kb-entry-reasoning kb-entry-reasoning-live" : "kb-entry-reasoning"
          }
          open={open}
          onToggle={onReasoningToggle}
        >
          <summary>
            <span>Reasoning</span>
            {streaming ? <span className="kb-stream-label">streaming</span> : null}
            {summary ? <span className="kb-entry-summary">{summary}</span> : null}
          </summary>
          <pre>
            {text || summary}
            {cursor}
          </pre>
        </details>
      ) : (
        <div className="kb-entry-text">
          {text || summary}
          {cursor}
        </div>
      )}
    </div>
  );
}
