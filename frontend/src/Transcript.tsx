import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useVirtualizer } from "@tanstack/react-virtual";
import { getTranscript, queryKeys } from "./api";
import type { ActivityNode, TranscriptEntry, TranscriptResponse } from "./types";
import { useNow } from "./hooks";
import { EmptyState, Skeleton } from "./components/Shared";
import {
  fmtTime,
  isAtScrollBottom,
  isNodeLive,
  mergeTranscriptEntries,
} from "./utils";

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
}: {
  cardId: string;
  node: ActivityNode | null;
  boardId?: string | null;
  variant?: TranscriptVariant;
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
    />
  );
}

function TranscriptView({
  cardId,
  node,
  variant,
}: {
  cardId: string;
  node: ActivityNode;
  variant: TranscriptVariant;
}) {
  const preview = variant === "preview";
  const scrollRef = useRef<HTMLDivElement>(null);
  // Set while an auto-scroll is in flight so its scroll events don't pause follow.
  const programmaticScrollRef = useRef(false);
  const [following, setFollowing] = useState(true);
  const [entries, setEntries] = useState<TranscriptEntry[]>([]);
  const [done, setDone] = useState(false);
  const [available, setAvailable] = useState<boolean | null>(null);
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
      // Tail responses (e.g. agy) are marked done even while the node is live,
      // so only stop polling once the node is finished AND the transcript is.
      if (!live && data?.done) return false;
      // A just-finished node still gets a final poll for its trailing entries.
      return live ? 2_000 : 5_000;
    },
  });

  const data = transcriptQuery.data;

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
    getItemKey: (index) => entries[index]?.seq ?? index,
  });

  const scrollToLatest = useCallback(() => {
    if (entries.length === 0) return;
    programmaticScrollRef.current = true;
    virtualizer.scrollToIndex(entries.length - 1, { align: "end" });
  }, [entries.length, virtualizer]);

  // Auto-scroll to the newest row while following. Both the panel and the
  // preview stay pinned to the bottom until the user scrolls up; scrolling
  // back to the bottom resumes following.
  const shouldFollow = following;
  useEffect(() => {
    if (!shouldFollow || entries.length === 0) return;
    scrollToLatest();
    // Ignore the scroll events this programmatic move emits (two frames is
    // enough for the browser to dispatch them), so follow state isn't flipped.
    let secondFrame = 0;
    const firstFrame = requestAnimationFrame(() => {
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
  }, [entries.length, shouldFollow, scrollToLatest]);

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

  return (
    <div className={preview ? "kb-transcript kb-transcript-preview" : "kb-transcript"}>
      <header className="kb-transcript-head">
        <div>
          <strong title={node.name}>{node.name}</strong>
          <span className="kb-muted kb-small"> · {node.id}</span>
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
                  key={entry.seq}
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
                  <TranscriptRow entry={entry} />
                </div>
              );
            })}
          </div>
        )}
      </div>
      {preview ? null : live && !done && !unavailable ? (
        <div className="kb-transcript-foot">Streaming…</div>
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

function TranscriptRow({ entry }: { entry: TranscriptEntry }) {
  const tool = entry.tool;
  const reasoning = /reason/i.test(entry.kind ?? "");
  const text = entry.text ?? "";
  const summary = entry.summary ?? (text ? text.slice(0, 160) : "");
  const status = entry.status ?? "";

  return (
    <div className="kb-entry" data-kind={entry.kind ?? ""}>
      <div className="kb-entry-meta">
        <span className="kb-mono kb-small">{fmtTime(entry.ts)}</span>
        {entry.role ? <span className={`kb-badge kb-role-${entry.role}`}>{entry.role}</span> : null}
        {entry.kind && !tool ? <span className="kb-badge">{entry.kind}</span> : null}
        {status ? <span className={`kb-badge kb-status-${status.toLowerCase()}`}>{status}</span> : null}
        <span className="kb-muted kb-small">#{entry.seq}</span>
      </div>

      {tool || /tool/i.test(entry.kind ?? "") ? (
        <details className="kb-entry-tool">
          <summary>
            <span className="kb-tool-name">{tool ?? "tool"}</span>
            <span className="kb-entry-summary">{summary}</span>
          </summary>
          <pre>{text || summary || "(no output)"}</pre>
        </details>
      ) : reasoning ? (
        <details className="kb-entry-reasoning">
          <summary>
            <span>Reasoning</span>
            {summary ? <span className="kb-entry-summary">{summary}</span> : null}
          </summary>
          <pre>{text || summary}</pre>
        </details>
      ) : (
        <div className="kb-entry-text">{text || summary}</div>
      )}
    </div>
  );
}
