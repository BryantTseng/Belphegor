import type { CSSProperties, HTMLAttributes } from "react";
import { useSortable } from "@dnd-kit/sortable";
import { CSS } from "@dnd-kit/utilities";
import type { Card } from "../types";
import { cardRef, isActiveHighLevel } from "../utils";
import { LabelChip, Spinner } from "./Shared";

interface CardTileViewProps {
  card: Card;
  onOpen: (cardId: string) => void;
  overlay?: boolean;
  nodeRef?: (element: HTMLElement | null) => void;
  dragHandleRef?: (element: HTMLButtonElement | null) => void;
  dragHandleProps?: HTMLAttributes<HTMLButtonElement>;
  style?: CSSProperties;
}

function GripIcon() {
  return (
    <svg viewBox="0 0 12 16" width="10" height="13" aria-hidden="true" focusable="false">
      <circle cx="3" cy="3" r="1" fill="currentColor" />
      <circle cx="9" cy="3" r="1" fill="currentColor" />
      <circle cx="3" cy="8" r="1" fill="currentColor" />
      <circle cx="9" cy="8" r="1" fill="currentColor" />
      <circle cx="3" cy="13" r="1" fill="currentColor" />
      <circle cx="9" cy="13" r="1" fill="currentColor" />
    </svg>
  );
}

/**
 * Presentational card. Never calls dnd-kit hooks, so it is safe inside
 * DragOverlay (which must not register a second sortable with the same id).
 */
export function CardTileView({
  card,
  onOpen,
  overlay,
  nodeRef,
  dragHandleRef,
  dragHandleProps,
  style,
}: CardTileViewProps) {
  const labels = card.labels ?? [];
  const checklistTotal = card.checklist_total ?? card.checklist_count ?? null;
  const checklistDone = card.checklist_done ?? null;
  const active = isActiveHighLevel(card.active ?? null);
  const ref = cardRef(card);
  const sessionTail = card.session_id ? card.session_id.slice(-8) : null;

  return (
    <article
      ref={nodeRef}
      style={style}
      className={`kb-card${active ? " kb-card-active" : ""}${overlay ? " kb-card-overlay" : ""}`}
      aria-label={`Card #${ref}: ${card.title}`}
    >
      <div className="kb-card-top">
        <div className="kb-card-labels">
          {labels.slice(0, 4).map((label) => (
            <LabelChip key={label.id} label={label} />
          ))}
          {labels.length > 4 ? <span className="kb-card-more">+{labels.length - 4}</span> : null}
        </div>
        <div className="kb-card-indicators">
          {active ? (
            <span className="kb-card-flag" title={card.active === "audit" ? "Audit running" : "Run active"}>
              <Spinner label="Agent running" />
              {card.active}
            </span>
          ) : null}
          <span className="kb-card-index kb-mono" title={`Card ${ref}`}>
            #{ref}
          </span>
        </div>
      </div>

      <button type="button" className="kb-card-title" onClick={() => onOpen(card.id)} title={card.title}>
        {card.title}
      </button>

      <div className="kb-card-foot">
        {checklistTotal != null ? (
          <span className="kb-card-meta" title="Checklist items">
            ☑ {checklistDone != null ? `${checklistDone}/` : ""}
            {checklistTotal}
          </span>
        ) : null}
        {sessionTail ? (
          <span className="kb-card-meta kb-card-session kb-mono" title={card.session_id ?? undefined}>
            ⌁ {sessionTail}
          </span>
        ) : null}
        {card.done ? <span className="kb-card-meta kb-ok">done</span> : null}
        {card.branch ? (
          <span className="kb-card-branch kb-mono" title={card.branch}>
            {card.branch}
          </span>
        ) : null}
        <button
          type="button"
          className="kb-drag-handle"
          ref={dragHandleRef}
          {...dragHandleProps}
          aria-label={`Drag card ${card.title}`}
          title="Drag card"
        >
          <GripIcon />
        </button>
      </div>
    </article>
  );
}

interface Props {
  card: Card;
  onOpen: (cardId: string) => void;
  dragging?: boolean;
  overlay?: boolean;
}

/** Sortable wrapper used inside board columns. */
export function CardTile({ card, onOpen, dragging, overlay }: Props) {
  const sortable = useSortable({ id: card.id, data: { type: "card", listId: card.list_id } });
  const style = overlay
    ? undefined
    : {
        transform: CSS.Transform.toString(sortable.transform),
        transition: sortable.transition,
        opacity: dragging ? 0.35 : 1,
      };
  const dragHandleProps: HTMLAttributes<HTMLButtonElement> = {
    ...sortable.attributes,
    ...sortable.listeners,
  };

  return (
    <CardTileView
      card={card}
      onOpen={onOpen}
      nodeRef={overlay ? undefined : sortable.setNodeRef}
      dragHandleRef={overlay ? undefined : sortable.setActivatorNodeRef}
      dragHandleProps={overlay ? undefined : dragHandleProps}
      style={style}
      overlay={overlay}
    />
  );
}
