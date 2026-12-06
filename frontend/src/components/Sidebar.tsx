import { useMemo, useState } from "react";
import type { BoardSummary, CardStatusFilter } from "../types";
import { useEscape } from "../hooks";
import { Spinner } from "./Shared";

interface Props {
  boards: BoardSummary[];
  activeBoardId: string | null;
  activeBoardCardCount?: number;
  liveBoardIds: ReadonlySet<string>;
  needsByBoard: ReadonlyMap<string, number>;
  statusFilter: CardStatusFilter;
  totalCount: number;
  activeCount: number;
  needsCount: number;
  loading: boolean;
  open: boolean;
  onSelectBoard: (boardId: string) => void;
  onStatusFilterChange: (filter: CardStatusFilter) => void;
  onClose: () => void;
}

interface ViewItem {
  filter: CardStatusFilter;
  label: string;
  count: number;
}

export function Sidebar({
  boards,
  activeBoardId,
  activeBoardCardCount,
  liveBoardIds,
  needsByBoard,
  statusFilter,
  totalCount,
  activeCount,
  needsCount,
  loading,
  open,
  onSelectBoard,
  onStatusFilterChange,
  onClose,
}: Props) {
  const [boardFilter, setBoardFilter] = useState("");

  useEscape(open, onClose);

  const query = boardFilter.trim().toLowerCase();
  const visibleBoards = useMemo(
    () => (query ? boards.filter((board) => board.name.toLowerCase().includes(query)) : boards),
    [boards, query],
  );

  const views: ViewItem[] = [
    { filter: "all", label: "All cards", count: totalCount },
    { filter: "active", label: "Running", count: activeCount },
    { filter: "needs", label: "Needs action", count: needsCount },
  ];

  const selectView = (filter: CardStatusFilter) => {
    onStatusFilterChange(filter);
    onClose();
  };

  const selectBoard = (boardId: string) => {
    onSelectBoard(boardId);
    onClose();
  };

  return (
    <>
      {open ? <div className="kb-sidebar-backdrop" onMouseDown={onClose} aria-hidden="true" /> : null}
      <aside className={`kb-sidebar${open ? " kb-sidebar-open" : ""}`} aria-label="Boards and views">
        <div className="kb-sidebar-head">
          <div className="kb-brand">
            <span className="kb-brand-mark" aria-hidden="true">kb</span>
            <span className="kb-brand-text">
              <strong>kb-agent</strong>
              <span>Boards</span>
            </span>
          </div>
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

        <section className="kb-sidebar-section" aria-labelledby="kb-sidebar-views">
          <div className="kb-sidebar-title" id="kb-sidebar-views">
            <span>Views</span>
          </div>
          <div className="kb-view-list">
            {views.map((view) => {
              const active = statusFilter === view.filter;
              return (
                <button
                  key={view.filter}
                  type="button"
                  className={`kb-view-row${active ? " kb-view-row-active" : ""}`}
                  onClick={() => selectView(view.filter)}
                  aria-pressed={active}
                >
                  <span className="kb-view-name">{view.label}</span>
                  <span className="kb-view-count">{view.count}</span>
                </button>
              );
            })}
          </div>
        </section>

        <div className="kb-sidebar-foot">
          <a className="kb-sidebar-link" href="/">
            <span aria-hidden="true">⌂</span> Console home
          </a>
          <a className="kb-sidebar-link" href="/board" target="_blank" rel="noopener noreferrer">
            <span aria-hidden="true">↗</span> Planka (legacy)
          </a>
        </div>
      </aside>
    </>
  );
}
