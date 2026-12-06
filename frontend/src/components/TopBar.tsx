import type { BoardViewMode, CardStatusFilter } from "../types";
import { labelColorHex } from "../utils";
import { Spinner } from "./Shared";

interface Props {
  boardName?: string;
  cardCount: number;
  live: boolean;
  viewMode: BoardViewMode;
  onViewModeChange: (mode: BoardViewMode) => void;
  search: string;
  onSearchChange: (value: string) => void;
  labels: ReadonlyArray<{ id: string; title: string; color?: string | null }>;
  labelFilter: string;
  onLabelFilterChange: (value: string) => void;
  statusFilter: CardStatusFilter;
  onStatusFilterChange: (filter: CardStatusFilter) => void;
  canCreate: boolean;
  refreshing: boolean;
  soundOn: boolean;
  onToggleSound: () => void;
  onNewCard: () => void;
  onRefresh: () => void;
  onOpenSidebar: () => void;
  onClearAll: () => void;
}

function IconSearch() {
  return (
    <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true" focusable="false">
      <circle cx="7" cy="7" r="4.5" fill="none" stroke="currentColor" strokeWidth="1.5" />
      <path d="M10.5 10.5 14 14" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
    </svg>
  );
}

function IconBoard() {
  return (
    <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true" focusable="false">
      <rect x="2" y="2.5" width="3.5" height="11" rx="1" fill="none" stroke="currentColor" strokeWidth="1.3" />
      <rect x="6.25" y="2.5" width="3.5" height="7.5" rx="1" fill="none" stroke="currentColor" strokeWidth="1.3" />
      <rect x="10.5" y="2.5" width="3.5" height="9.5" rx="1" fill="none" stroke="currentColor" strokeWidth="1.3" />
    </svg>
  );
}

function IconList() {
  return (
    <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true" focusable="false">
      <path d="M4 4h9M4 8h9M4 12h9" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
      <circle cx="2" cy="4" r="0.8" fill="currentColor" />
      <circle cx="2" cy="8" r="0.8" fill="currentColor" />
      <circle cx="2" cy="12" r="0.8" fill="currentColor" />
    </svg>
  );
}

function IconPlus() {
  return (
    <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true" focusable="false">
      <path d="M8 3v10M3 8h10" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />
    </svg>
  );
}

function IconRefresh() {
  return (
    <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true" focusable="false">
      <path
        d="M13 8a5 5 0 1 1-1.6-3.7M13 3.5V7h-3.5"
        fill="none"
        stroke="currentColor"
        strokeWidth="1.4"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

function IconBell() {
  return (
    <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true" focusable="false">
      <path
        d="M8 2a3.25 3.25 0 0 0-3.25 3.25c0 2.4-.7 3.6-1.5 4.4h9.5c-.8-.8-1.5-2-1.5-4.4A3.25 3.25 0 0 0 8 2Z"
        fill="none"
        stroke="currentColor"
        strokeWidth="1.3"
        strokeLinejoin="round"
      />
      <path
        d="M6.6 12a1.5 1.5 0 0 0 2.8 0"
        fill="none"
        stroke="currentColor"
        strokeWidth="1.3"
        strokeLinecap="round"
      />
    </svg>
  );
}

function IconBellOff() {
  return (
    <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true" focusable="false">
      <path
        d="M8 2a3.25 3.25 0 0 0-3.25 3.25c0 2.4-.7 3.6-1.5 4.4h9.5c-.8-.8-1.5-2-1.5-4.4A3.25 3.25 0 0 0 8 2Z"
        fill="none"
        stroke="currentColor"
        strokeWidth="1.3"
        strokeLinejoin="round"
      />
      <path
        d="M6.6 12a1.5 1.5 0 0 0 2.8 0"
        fill="none"
        stroke="currentColor"
        strokeWidth="1.3"
        strokeLinecap="round"
      />
      <path d="M2.5 2.5 13.5 13.5" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
    </svg>
  );
}

function IconMenu() {
  return (
    <svg viewBox="0 0 16 16" width="15" height="15" aria-hidden="true" focusable="false">
      <path d="M3 4h10M3 8h10M3 12h10" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
    </svg>
  );
}

const STATUS_LABELS: Record<CardStatusFilter, string> = {
  all: "All statuses",
  active: "Running",
  idle: "Idle",
  needs: "Needs action",
};

export function TopBar({
  boardName,
  cardCount,
  live,
  viewMode,
  onViewModeChange,
  search,
  onSearchChange,
  labels,
  labelFilter,
  onLabelFilterChange,
  statusFilter,
  onStatusFilterChange,
  canCreate,
  refreshing,
  soundOn,
  onToggleSound,
  onNewCard,
  onRefresh,
  onOpenSidebar,
  onClearAll,
}: Props) {
  const selectedLabel = labelFilter === "all" ? null : labels.find((label) => label.id === labelFilter) ?? null;
  const labelTitle = labelFilter === "all" ? null : selectedLabel?.title ?? labelFilter;
  const hasFilters = search.trim().length > 0 || labelFilter !== "all" || statusFilter !== "all";

  return (
    <div className="kb-topbar">
      <div className="kb-topbar-main">
        <div className="kb-topbar-title">
          <button
            type="button"
            className="kb-btn kb-btn-ghost kb-mobile-boards"
            onClick={onOpenSidebar}
            aria-label="Open boards sidebar"
            title="Boards"
          >
            <IconMenu />
            <span>Boards</span>
          </button>
          <div className="kb-topbar-heading">
            <div className="kb-topbar-name-row">
              <h2 className="kb-topbar-name" title={boardName ?? "Board"}>
                {boardName ?? "Loading board…"}
              </h2>
              <span className="kb-board-count" title="Cards on this board">
                {cardCount}
              </span>
              {live ? (
                <span className="kb-live-pill" title="Board has active runs, audits, or plans">
                  <Spinner label="Board has active runs, audits, or plans" />
                </span>
              ) : null}
            </div>
            <div className="kb-topbar-sub">
              {viewMode === "board"
                ? "Drag cards between columns, or switch to list view."
                : "Grouped by column · sorted by position."}
            </div>
          </div>
        </div>

        <div className="kb-topbar-actions">
          <div className="kb-segment" role="group" aria-label="Board view">
            <button
              type="button"
              className={`kb-segment-btn${viewMode === "board" ? " kb-segment-active" : ""}`}
              onClick={() => onViewModeChange("board")}
              aria-pressed={viewMode === "board"}
              title="Board view"
            >
              <IconBoard />
              <span>Board</span>
            </button>
            <button
              type="button"
              className={`kb-segment-btn${viewMode === "list" ? " kb-segment-active" : ""}`}
              onClick={() => onViewModeChange("list")}
              aria-pressed={viewMode === "list"}
              title="List view"
            >
              <IconList />
              <span>List</span>
            </button>
          </div>

          <label className="kb-search">
            <span className="kb-search-icon" aria-hidden="true">
              <IconSearch />
            </span>
            <input
              type="search"
              value={search}
              onChange={(event) => onSearchChange(event.target.value)}
              placeholder="Search cards…"
              aria-label="Search cards"
            />
          </label>

          <label className="kb-select-wrap">
            <span className="kb-sr-only">Filter by label</span>
            <select
              className="kb-select"
              value={labelFilter}
              onChange={(event) => onLabelFilterChange(event.target.value)}
              aria-label="Filter by label"
            >
              <option value="all">All labels</option>
              {labels.map((label) => (
                <option key={label.id} value={label.id}>
                  {label.title}
                </option>
              ))}
            </select>
          </label>

          <button
            type="button"
            className={`kb-btn kb-btn-icon kb-sound-toggle${soundOn ? " kb-sound-on" : ""}`}
            onClick={onToggleSound}
            aria-pressed={soundOn}
            aria-label="Need-action sound"
            title={
              soundOn
                ? "Need-action sound: on (click to mute)"
                : "Need-action sound: off (click to unmute)"
            }
          >
            {soundOn ? <IconBell /> : <IconBellOff />}
          </button>

          <button
            type="button"
            className="kb-btn kb-btn-icon"
            onClick={onRefresh}
            disabled={refreshing}
            aria-busy={refreshing}
            aria-label="Refresh board"
            title="Refresh"
          >
            <span className={refreshing ? "kb-icon-spin" : undefined}>
              <IconRefresh />
            </span>
          </button>

          <button
            type="button"
            className="kb-btn kb-btn-primary kb-new-card"
            onClick={onNewCard}
            disabled={!canCreate}
          >
            <IconPlus />
            <span>New card</span>
          </button>
        </div>
      </div>

      {hasFilters ? (
        <div className="kb-filter-chips" aria-label="Active filters">
          <span className="kb-filter-label">Filters</span>
          {search.trim() ? (
            <span className="kb-chip">
              <span className="kb-chip-key">Search</span>
              <span className="kb-chip-value" title={search}>
                {search}
              </span>
              <button
                type="button"
                className="kb-chip-x"
                onClick={() => onSearchChange("")}
                aria-label="Clear search filter"
              >
                ✕
              </button>
            </span>
          ) : null}
          {labelTitle ? (
            <span className="kb-chip">
              <span
                className="kb-chip-swatch"
                aria-hidden="true"
                style={{ backgroundColor: labelColorHex(selectedLabel?.color) ?? "var(--muted)" }}
              />
              <span className="kb-chip-key">Label</span>
              <span className="kb-chip-value" title={labelTitle}>
                {labelTitle}
              </span>
              <button
                type="button"
                className="kb-chip-x"
                onClick={() => onLabelFilterChange("all")}
                aria-label="Clear label filter"
              >
                ✕
              </button>
            </span>
          ) : null}
          {statusFilter !== "all" ? (
            <span className="kb-chip">
              <span className="kb-chip-key">Status</span>
              <span className="kb-chip-value">{STATUS_LABELS[statusFilter]}</span>
              <button
                type="button"
                className="kb-chip-x"
                onClick={() => onStatusFilterChange("all")}
                aria-label="Clear status filter"
              >
                ✕
              </button>
            </span>
          ) : null}
          <button type="button" className="kb-chip-clear-all" onClick={onClearAll}>
            Clear all
          </button>
        </div>
      ) : null}
    </div>
  );
}
