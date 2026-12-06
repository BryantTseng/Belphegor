import { useDroppable } from "@dnd-kit/core";
import { SortableContext, verticalListSortingStrategy } from "@dnd-kit/sortable";
import { stageKey } from "../stageTone";
import type { BoardColumn as BoardColumnType, Card } from "../types";
import { CardTile } from "./CardTile";
import { EmptyState } from "./Shared";

interface Props {
  column: BoardColumnType;
  cards: Card[];
  activeCardId: string | null;
  onOpenCard: (cardId: string) => void;
  onAddCard: (listId: string) => void;
  /** Live drop-target flag from the drag loop; falls back to dnd-kit's isOver. */
  isDropTarget?: boolean;
}

export function BoardColumn({
  column,
  cards,
  activeCardId,
  onOpenCard,
  onAddCard,
  isDropTarget,
}: Props) {
  const drop = useDroppable({
    id: `col:${column.id}`,
    data: { type: "column", listId: column.id },
  });
  const isDone = column.type === "closed" || column.name.trim().toLowerCase() === "done";
  const isOver = isDropTarget ?? drop.isOver;
  const stage = stageKey(column.name, column.type);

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
                dragging={activeCardId === card.id}
              />
            ))
          )}
        </SortableContext>
      </div>
    </section>
  );
}
