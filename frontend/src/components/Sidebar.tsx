import { useMemo, useState } from "react";
import type { BoardSummary } from "../types";
import { useEscape } from "../hooks";
import { Spinner } from "./Shared";

interface Props {
  boards: BoardSummary[];
  activeBoardId: string | null;
  activeBoardCardCount?: number;
  liveBoardIds: ReadonlySet<string>;
  needsByBoard: ReadonlyMap<string, number>;
  loading: boolean;
  open: boolean;
  onSelectBoard: (boardId: string) => void;
  onClose: () => void;
}

function boardInitials(name: string): string {
  const words = name.trim().split(/\s+/).filter((word) => word.length > 0);
  if (words.length === 0) return "•";
  const [first = "", second] = words;
  if (second) return (first.slice(0, 1) + second.slice(0, 1)).toUpperCase();
  return first.slice(0, 2).toUpperCase();
}

export function Sidebar({
  boards,
  activeBoardId,
  activeBoardCardCount,
  liveBoardIds,
  needsByBoard,
  loading,
  open,
  onSelectBoard,
  onClose,
}: Props) {
  const [boardFilter, setBoardFilter] = useState("");

  useEscape(open, onClose);

  const query = boardFilter.trim().toLowerCase();
  const visibleBoards = useMemo(
    () => (query ? boards.filter((board) => board.name.toLowerCase().includes(query)) : boards),
    [boards, query],
  );

  const selectBoard = (boardId: string) => {
    onSelectBoard(boardId);
    onClose();
  };

  return (
    <>
      {open ? <div className="kb-sidebar-backdrop" onMouseDown={onClose} aria-hidden="true" /> : null}
      <aside className={`kb-sidebar kb-rail${open ? " kb-sidebar-open" : ""}`} aria-label="Boards">
        <div className="kb-sidebar-head">
          <button
            type="button"
            className="kb-btn kb-btn-ghost kb-sidebar-close"
            onClick={onClose}
            aria-label="Close boards sidebar"
            title="Close (Esc)"
          >
            ✕
          </button>
        </div>

        <section className="kb-sidebar-section" aria-labelledby="kb-sidebar-boards">
          <div className="kb-sidebar-title" id="kb-sidebar-boards">
            <span>Boards</span>
            <span className="kb-sidebar-title-count">{boards.length}</span>
          </div>
          <input
            type="search"
            className="kb-board-filter"
            value={boardFilter}
            onChange={(event) => setBoardFilter(event.target.value)}
            placeholder="Filter boards…"
            aria-label="Filter boards"
          />
          <div className="kb-board-list">
            {loading ? (
              <div className="kb-sidebar-note">Loading boards…</div>
            ) : visibleBoards.length === 0 ? (
              <div className="kb-sidebar-note">{boards.length ? "No matching boards." : "No boards yet."}</div>
            ) : (
              visibleBoards.map((board) => {
                const active = board.id === activeBoardId;
                const live = liveBoardIds.has(board.id);
                const count = active ? (activeBoardCardCount ?? board.card_count) : board.card_count;
                const needs = needsByBoard.get(board.id) ?? 0;
                const title =
                  needs > 0
                    ? `${board.name} — ${needs} ${needs === 1 ? "card needs" : "cards need"} action`
                    : board.name;
                return (
                  <button
                    key={board.id}
                    type="button"
                    className={`kb-board-row${active ? " kb-board-row-active" : ""}`}
                    onClick={() => selectBoard(board.id)}
                    aria-current={active ? "page" : undefined}
                    title={title}
                  >
                    <span className="kb-board-avatar" aria-hidden="true">{boardInitials(board.name)}</span>
                    <span className="kb-board-state">
                      {live ? (
                        <Spinner label={`${board.name} has active cards`} />
                      ) : needs > 0 ? (
                        <span className="kb-board-dot kb-board-dot-needs" aria-hidden="true" />
                      ) : (
                        <span className="kb-board-dot" aria-hidden="true" />
                      )}
                    </span>
                    <span className="kb-board-name">{board.name}</span>
                    <span
                      className={`kb-board-count${needs > 0 ? " kb-board-count-needs" : ""}`}
                      title={`${count} cards`}
                    >
                      {count}
                    </span>
                    {needs > 0 ? (
                      <span className="kb-sr-only">
                        {needs} {needs === 1 ? "card needs action" : "cards need action"}
                      </span>
                    ) : null}
                  </button>
                );
              })
            )}
          </div>
          <a className="kb-sidebar-link" href="/boards">
            <span aria-hidden="true">＋</span> New board
          </a>
        </section>
      </aside>
    </>
  );
}
