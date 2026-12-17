import type { BoardColumn, Card } from "../types";
import {
  activeFlagLabel,
  cardRef,
  compareCardsByPosition,
  isActiveHighLevel,
  isQueued,
} from "../utils";
import { isUnseenNeedsAction } from "../needActionSeen";
import { stageKey } from "../stageTone";
import { SelectMenu } from "./SelectMenu";
import { SelectCheckbox, visibleLabels } from "./CardTile";
import { ChecklistIcon, CommentIcon, LabelChip } from "./Shared";

interface Props {
  columns: BoardColumn[];
  cards: Card[];
  movePending: boolean;
  onOpenCard: (cardId: string) => void;
  onMove: (cardId: string, listId: string) => void;
  needsSeen: ReadonlySet<string>;
  selectedIds: ReadonlySet<string>;
  onToggleSelect: (cardId: string) => void;
  onModifierSelect: (cardId: string, mode: "toggle" | "range") => void;
}

export function ListView({
  columns,
  cards,
  movePending,
  onOpenCard,
  onMove,
  needsSeen,
  selectedIds,
  onToggleSelect,
  onModifierSelect,
}: Props) {
  return (
    <div className="kb-list">
      {columns.map((column) => {
        const columnCards = cards
          .filter((card) => card.list_id === column.id)
          .sort(compareCardsByPosition);
        const stage = stageKey(column.name, column.type);
        return (
          <section
            key={column.id}
            data-stage={stage}
            className="kb-list-group"
            aria-label={`${column.name} cards`}
          >
            <header className="kb-list-group-head">
              <h2>{column.name}</h2>
              <span className="kb-count">{columnCards.length}</span>
            </header>

            {columnCards.length === 0 ? (
              <div className="kb-list-empty">No cards</div>
            ) : (
              columnCards.map((card) => {
                const active = isActiveHighLevel(card.active ?? null);
                const queued = isQueued(card.active ?? null);
                const activeFlag = activeFlagLabel(card.active ?? null);
                const labels = visibleLabels(card.labels);
                const checklistTotal = card.checklist_total ?? card.checklist_count ?? null;
                const checklistDone = card.checklist_done ?? null;
                const commentCount = card.comment_count ?? 0;
                const selected = selectedIds.has(card.id);
                const needsAction = isUnseenNeedsAction(card.id, column.name, needsSeen);
                // The active rail already marks a live run, so the row drops the
                // pill: the status text moves to the accessible name and the
                // hover tooltip instead.
                return (
                  <div
                    key={card.id}
                    data-stage={stage}
                    className={`kb-list-row${active ? " kb-list-row-active" : ""}${
                      queued ? " kb-list-row-queued" : ""
                    }${needsAction ? " kb-list-row-needs" : ""}${
                      selected ? " kb-list-row-selected" : ""
                    }`}
                    aria-label={`Card #${cardRef(card)}: ${card.title}${
                      active ? ` · ${activeFlag.title}` : ""
                    }`}
                    title={active ? activeFlag.title : undefined}
                    onClick={(event) => {
                      const target = event.target as HTMLElement;
                      if (target.closest("button, select, a, input")) return;
                      if (event.shiftKey) {
                        onModifierSelect(card.id, "range");
                        return;
                      }
                      if (event.metaKey || event.ctrlKey) {
                        onModifierSelect(card.id, "toggle");
                        return;
                      }
                      onOpenCard(card.id);
                    }}
                  >
                    <SelectCheckbox
                      checked={selected}
                      label={`Select card #${cardRef(card)}`}
                      onToggle={() => onToggleSelect(card.id)}
                    />

                    <span className="kb-list-id kb-mono" title={`Card ${cardRef(card)}`}>
                      #{cardRef(card)}
                    </span>

                    <button
                      type="button"
                      className="kb-list-title"
                      onClick={() => onOpenCard(card.id)}
                      title={card.title}
                    >
                      {card.title}
                    </button>

                    <span className="kb-list-labels">
                      {labels.slice(0, 4).map((label) => (
                        <LabelChip key={label.id} label={label} variant="tag" />
                      ))}
                      {labels.length > 4 ? (
                        <span className="kb-card-more">+{labels.length - 4}</span>
                      ) : null}
                    </span>

                    <span className="kb-list-meta">
                      {queued ? (
                        <span className="kb-list-queued-badge" title="Queued">
                          queued
                        </span>
                      ) : null}
                      {card.branch ? (
                        <span className="kb-list-branch kb-mono" title={card.branch}>
                          {card.branch}
                        </span>
                      ) : null}
                      {checklistTotal != null ? (
                        <span className="kb-card-meta" title="Checklist items">
                          <ChecklistIcon /> {checklistDone != null ? `${checklistDone}/` : ""}
                          {checklistTotal}
                        </span>
                      ) : null}
                      <span
                        className="kb-card-meta"
                        title={`${commentCount} comment${commentCount === 1 ? "" : "s"}`}
                      >
                        <CommentIcon /> {commentCount}
                      </span>
                      {card.done ? <span className="kb-card-meta kb-ok">done</span> : null}
                    </span>

                    <div className="kb-list-move" onClick={(event) => event.stopPropagation()}>
                      <SelectMenu
                        className="kb-list-move-menu"
                        align="end"
                        value={card.list_id}
                        disabled={movePending}
                        options={columns.map((column) => ({ id: column.id, label: column.name }))}
                        onChange={(id) => onMove(card.id, id)}
                        ariaLabel={`Move ${card.title} to column`}
                        title="Move to…"
                      />
                    </div>
                  </div>
                );
              })
            )}
          </section>
        );
      })}
    </div>
  );
}
