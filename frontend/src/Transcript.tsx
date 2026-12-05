import { useEffect, useMemo, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useVirtualizer } from "@tanstack/react-virtual";
import { getTranscript, queryKeys } from "./api";
import type { ActivityNode, TranscriptEntry } from "./types";
import { useNow } from "./hooks";
import { EmptyState, Skeleton } from "./components/Shared";
import { fmtTime, isNodeLive } from "./utils";

interface Session {
  key: string;
  cursor: number;
  lastSeq: number;
}

export function Transcript({
  cardId,
  node,
  boardId: _boardId,
}: {
  cardId: string;
  node: ActivityNode | null;
  boardId?: string | null;
}) {
  void _boardId;
  if (!node) {
    return (
      <div className="kb-transcript">
        <EmptyState>Select a run or subagent to view its transcript.</EmptyState>
      </div>
    );
  }
  return <TranscriptView key={`${cardId}:${node.id}`} cardId={cardId} node={node} />;
}

function TranscriptView({ cardId, node }: { cardId: string; node: ActivityNode }) {
  const scrollRef = useRef<HTMLDivElement>(null);
  const atBottomRef = useRef(true);
  const [entries, setEntries] = useState<TranscriptEntry[]>([]);
  const [done, setDone] = useState(false);
  const [available, setAvailable] = useState<boolean | null>(null);
  const live = isNodeLive(node);
  const now = useNow(live);

  // Cursor/seq state is scoped to this node (the parent keys the component).
  const session = useMemo<Session>(
    () => ({ key: `${cardId}:${node.id}`, cursor: 0, lastSeq: -1 }),
    [cardId, node.id],
  );

  const transcriptQuery = useQuery({
    queryKey: queryKeys.transcript(cardId, node.id),
    queryFn: ({ signal }) =>
      getTranscript(cardId, node.id, session.cursor, 200, signal),
    enabled: node.has_transcript !== false,
    refetchInterval: (query) => {
      const data = query.state.data;
      if (!live || data?.done) return false;
      return 2_000;
    },
  });

  const data = transcriptQuery.data;

  useEffect(() => {
    if (!data) return;
    setAvailable(data.available ?? true);
    setDone(!!data.done);
    const fresh = (data.entries ?? []).filter((entry) => entry.seq > session.lastSeq);
    if (fresh.length > 0) {
      session.lastSeq = fresh.reduce((max, entry) => Math.max(max, entry.seq), session.lastSeq);
      setEntries((previous) => {
        const seen = new Set(previous.map((entry) => entry.seq));
        return [...previous, ...fresh.filter((entry) => !seen.has(entry.seq))];
      });
    }
    const next = data.next_cursor;
    if (typeof next === "number" && next > session.cursor) session.cursor = next;
    else if (typeof next !== "number" && session.lastSeq >= 0) session.cursor = session.lastSeq + 1;
  }, [data, session]);

  const virtualizer = useVirtualizer({
    count: entries.length,
    getScrollElement: () => scrollRef.current,
    estimateSize: () => 72,
    overscan: 10,
    getItemKey: (index) => entries[index]?.seq ?? index,
  });

  // Auto-scroll while live, but respect a user who scrolled up.
  useEffect(() => {
    if (!live || entries.length === 0 || !atBottomRef.current) return;
    virtualizer.scrollToIndex(entries.length - 1, { align: "end" });
  }, [entries.length, live, virtualizer]);

  const onScroll = () => {
    const el = scrollRef.current;
    if (!el) return;
    atBottomRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 64;
  };

  const unavailable = node.has_transcript === false || available === false;

  return (
    <div className="kb-transcript">
      <header className="kb-transcript-head">
        <div>
          <strong title={node.name}>{node.name}</strong>
          <span className="kb-muted kb-small"> · {node.id}</span>
        </div>
        <div className="kb-transcript-status">
          {live ? (
            <span className="kb-live-pill">
              <span className="kb-dot kb-dot-live" aria-hidden="true" /> live · {fmtTime(new Date(now).toISOString())}
            </span>
          ) : (
            <span className="kb-muted kb-small">{entries.length} entries</span>
          )}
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
      {live && !done && !unavailable ? (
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
          <summary>Reasoning</summary>
          <pre>{text || summary}</pre>
        </details>
      ) : (
        <div className="kb-entry-text">{text || summary}</div>
      )}
    </div>
  );
}
