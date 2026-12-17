import { useLayoutEffect, useRef, useState } from "react";
import { useDroppable } from "@dnd-kit/core";
import { SortableContext, verticalListSortingStrategy } from "@dnd-kit/sortable";
import { isCardCollapsed, isDoneColumn, type CollapseOverrides } from "../cardCollapse";
import { isUnseenNeedsAction } from "../needActionSeen";
import { stageKey } from "../stageTone";
import type { BoardColumn as BoardColumnType, Card } from "../types";
import { CardTile, CardTileView, ChevronIcon } from "./CardTile";
import { EmptyState } from "./Shared";

interface Props {
  column: BoardColumnType;
  cards: Card[];
  activeCardId: string | null;
  onOpenCard: (cardId: string) => void;
  onAddCard: (listId: string) => void;
  /** Per-card collapse overrides keyed by card id (done columns default collapsed). */
  overrides: CollapseOverrides;
  /** Card ids already opened while in a needs-action column. */
  needsSeen: ReadonlySet<string>;
  /** Toggle one card; the Done flag selects the default state being overridden. */
  onToggleCard: (cardId: string, doneColumn: boolean) => void;
  /** Collapse/expand every card currently in the column. */
  onSetColumn: (cardIds: string[], collapsed: boolean) => void;
  /** Live drop-target flag from the drag loop; falls back to dnd-kit's isOver. */
  isDropTarget?: boolean;
  /** Visual insertion slot among this column's rendered cards, or null. */
  previewIndex?: number | null;
  /** Card being dragged; measured for the preview slot's height. */
  previewCard?: Card | null;
  /** Multi-select state and handlers; omitted when selection is off. */
  selectedIds?: ReadonlySet<string>;
  onToggleSelect?: (cardId: string) => void;
  onModifierSelect?: (cardId: string, mode: "toggle" | "range") => void;
}

export function BoardColumn({
  column,
  cards,
  activeCardId,
  onOpenCard,
  onAddCard,
  overrides,
  needsSeen,
  onToggleCard,
  onSetColumn,
  isDropTarget,
  previewIndex,
  previewCard,
  selectedIds,
  onToggleSelect,
  onModifierSelect,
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

  const bodyRef = useRef<HTMLDivElement | null>(null);
  const measureRef = useRef<HTMLDivElement | null>(null);
  const [slot, setSlot] = useState<{ height: number; gap: number }>({ height: 0, gap: 8 });

  const previewActive = previewIndex != null && previewCard != null;
  const clampedIndex =
    previewActive && previewIndex != null
      ? Math.max(0, Math.min(previewIndex, cards.length))
      : null;
  const previewCollapsed = previewCard ? isCardCollapsed(previewCard.id, isDone, overrides) : false;

  // The dragged card keeps its own size in the target column (including its
  // collapsed state), so measure a hidden clone instead of guessing.
  useLayoutEffect(() => {
    if (!previewActive) return;
    const node = measureRef.current;
    if (!node) return;
    const height = node.getBoundingClientRect().height;
    if (!(height > 0)) return;
    const rawGap = bodyRef.current
      ? window.getComputedStyle(bodyRef.current).rowGap
      : "";
    const parsedGap = Number.parseFloat(rawGap);
    const gap = Number.isFinite(parsedGap) ? parsedGap : 8;
    setSlot((prev) =>
      Math.abs(prev.height - height) > 0.5 || Math.abs(prev.gap - gap) > 0.5
        ? { height, gap }
        : prev,
    );
  }, [previewActive, previewCard?.id, previewCollapsed]);

  const offset = slot.height + slot.gap;
  // Cards from the insertion point down slide by one slot; the tail below the
  // last card gets a dashed placeholder instead.
  const midList =
    previewActive && clampedIndex != null && clampedIndex < cards.length && slot.height > 0;
  const showGhost = previewActive && clampedIndex != null && clampedIndex >= cards.length;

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
                ? `Expand cards in ${column.name}`
                : `Collapse cards in ${column.name}`
            }
            title={
              allCollapsed
                ? `Expand cards in ${column.name}`
                : `Collapse cards in ${column.name}`
            }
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

      <div
        ref={bodyRef}
        className="kb-column-body"
        style={midList ? { paddingBottom: offset } : undefined}
      >
        {previewActive && previewCard ? (
          <div ref={measureRef} className="kb-drop-measure" aria-hidden="true">
            <CardTileView
              card={previewCard}
              onOpen={() => undefined}
              collapsed={previewCollapsed}
              onToggleCollapse={() => undefined}
            />
          </div>
        ) : null}
        <SortableContext items={cards.map((card) => card.id)} strategy={verticalListSortingStrategy}>
          {cards.length === 0 && !showGhost ? <EmptyState>Drop cards here</EmptyState> : null}
          {cards.map((card, index) => (
            <CardTile
              key={card.id}
              card={card}
              onOpen={onOpenCard}
              collapsed={isCardCollapsed(card.id, isDone, overrides)}
              needsAction={isUnseenNeedsAction(card.id, column.name, needsSeen)}
              onToggleCollapse={() => onToggleCard(card.id, isDone)}
              dragging={activeCardId === card.id}
              previewShift={
                midList && clampedIndex != null && index >= clampedIndex ? offset : 0
              }
              selected={selectedIds?.has(card.id) ?? false}
              onToggleSelect={onToggleSelect}
              onModifierSelect={onModifierSelect}
            />
          ))}
          {showGhost ? (
            <div
              className="kb-card-drop-gap"
              style={{ height: slot.height > 0 ? slot.height : 64 }}
              aria-hidden="true"
            />
          ) : null}
        </SortableContext>
      </div>
    </section>
  );
}
