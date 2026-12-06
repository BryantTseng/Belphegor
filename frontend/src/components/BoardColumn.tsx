import { useDroppable } from "@dnd-kit/core";
import { SortableContext, verticalListSortingStrategy } from "@dnd-kit/sortable";
import { isCardCollapsed, isDoneColumn, type CollapseOverrides } from "../cardCollapse";
import { stageKey } from "../stageTone";
import type { BoardColumn as BoardColumnType, Card } from "../types";
import { CardTile, ChevronIcon } from "./CardTile";
import { EmptyState } from "./Shared";

interface Props {
  column: BoardColumnType;
  cards: Card[];
  activeCardId: string | null;
  onOpenCard: (cardId: string) => void;
  onAddCard: (listId: string) => void;
  /** Per-card collapse overrides keyed by card id (done columns default collapsed). */
  overrides: CollapseOverrides;
  /** Toggle one card; the Done flag selects the default state being overridden. */
  onToggleCard: (cardId: string, doneColumn: boolean) => void;
  /** Collapse/expand every card currently in the column. */
  onSetColumn: (cardIds: string[], collapsed: boolean) => void;
  /** Live drop-target flag from the drag loop; falls back to dnd-kit's isOver. */
  isDropTarget?: boolean;
}

export function BoardColumn({
  column,
  cards,
  activeCardId,
  onOpenCard,
  onAddCard,
  overrides,
  onToggleCard,
  onSetColumn,
  isDropTarget,
}: Props) {
  const drop = useDroppable({
    id: `col:${column.id}`,
    data: { type: "column", listId: column.id },
  });
  const isDone = isDoneColumn(column);
  const isOver = isDropTarget ?? drop.isOver;
  const stage = stageKey(column.name, column.type);
  const allCollapsed =
    cards.length > 0 && cards.every((card) => isCardCollapsed(card.id, isDone, overrides));

  return (
    <section
      ref={drop.setNodeRef}
      data-stage={stage}
      className={`kb-column${isDone ? " kb-column-done" : ""}${isOver ? " kb-column-over" : ""}`}
      aria-label={`${column.name} column`}
    >
      <header className="kb-column-head">
        <h2>{column.name}</h2>
        <span className="kb-count" title="Cards in this column">
          {cards.length}
        </span>
        {cards.length > 0 ? (
          <button
            type="button"
            className="kb-btn kb-btn-ghost kb-btn-sm kb-column-toggle"
            onClick={() => onSetColumn(cards.map((card) => card.id), !allCollapsed)}
            aria-label={
              allCollapsed
                ? `Expand all cards in ${column.name}`
                : `Collapse all cards in ${column.name}`
            }
            title={
              allCollapsed
                ? `Expand all cards in ${column.name}`
                : `Collapse all cards in ${column.name}`
            }
            aria-expanded={!allCollapsed}
          >
            <ChevronIcon collapsed={allCollapsed} />
          </button>
        ) : null}
        <button
          type="button"
          className="kb-btn kb-btn-ghost kb-btn-sm"
          onClick={() => onAddCard(column.id)}
          aria-label={`Add card to ${column.name}`}
          title="New card here"
        >
          +
        </button>
      </header>

      <div className="kb-column-body">
        <SortableContext items={cards.map((card) => card.id)} strategy={verticalListSortingStrategy}>
          {cards.length === 0 ? (
            <EmptyState>Drop cards here</EmptyState>
          ) : (
            cards.map((card) => (
              <CardTile
                key={card.id}
                card={card}
                onOpen={onOpenCard}
                collapsed={isCardCollapsed(card.id, isDone, overrides)}
                onToggleCollapse={() => onToggleCard(card.id, isDone)}
                dragging={activeCardId === card.id}
              />
            ))
          )}
        </SortableContext>
      </div>
    </section>
  );
}
