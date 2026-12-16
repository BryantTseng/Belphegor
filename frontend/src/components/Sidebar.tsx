import { useMemo, useState } from "react";
import type { BoardSummary } from "../types";
import { useEscape } from "../hooks";

interface Props {
  boards: BoardSummary[];
  activeBoardId: string | null;
  liveBoardIds: ReadonlySet<string>;
  needsByBoard: ReadonlyMap<string, number>;
  /** Per-board open (non-Done, non-Backlog) counts; boards with none are omitted. */
  openByBoard: ReadonlyMap<string, number>;
  loading: boolean;
  open: boolean;
  onSelectBoard: (boardId: string) => void;
  onClose: () => void;
}

export function Sidebar({
  boards,
  activeBoardId,
  liveBoardIds,
  needsByBoard,
  openByBoard,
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
      <aside className={`kb-sidebar${open ? " kb-sidebar-open" : ""}`} aria-label="Boards">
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
                const needs = needsByBoard.get(board.id) ?? 0;
                const openCount = openByBoard.get(board.id) ?? 0;
                // Actionable signal first: cards needing action outrank the open backlog.
                const count = needs > 0 ? needs : openCount;
                const title =
                  needs > 0
                    ? `${board.name} — ${needs} ${needs === 1 ? "card needs" : "cards need"} action`
                    : board.name;
                return (
                  <button
                    key={board.id}
                    type="button"
                    className={`kb-board-row${active ? " kb-board-row-active" : ""}${live ? " kb-board-row-running" : ""}`}
                    onClick={() => selectBoard(board.id)}
                    aria-current={active ? "page" : undefined}
                    title={title}
                  >
                    <span className="kb-board-state">
                      {needs > 0 ? (
                        <span className="kb-board-dot kb-board-dot-needs" aria-hidden="true" />
                      ) : (
                        <span className="kb-board-dot" aria-hidden="true" />
                      )}
                    </span>
                    <span className="kb-board-name">{board.name}</span>
                    {count > 0 ? (
                      <span
                        className={`kb-board-count${needs > 0 ? " kb-board-count-needs" : ""}`}
                        aria-hidden="true"
                        title={
                          needs > 0
                            ? `${needs} card${needs === 1 ? "" : "s"} need${needs === 1 ? "s" : ""} action`
                            : `${openCount} open card${openCount === 1 ? "" : "s"} (Done and Backlog excluded)`
                        }
                      >
                        {count}
                      </span>
                    ) : null}
                    {needs > 0 ? (
                      <span className="kb-sr-only">
                        {needs} {needs === 1 ? "card needs action" : "cards need action"}
                      </span>
                    ) : openCount > 0 ? (
                      <span className="kb-sr-only">
                        {openCount} open {openCount === 1 ? "card" : "cards"}
                      </span>
                    ) : null}
                    {live ? (
                      <span className="kb-sr-only" role="status">
                        {board.name} has active cards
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
