import type {
  CSSProperties,
  HTMLAttributes,
  JSX,
  KeyboardEvent as ReactKeyboardEvent,
  KeyboardEventHandler,
  MouseEvent as ReactMouseEvent,
  PointerEvent as ReactPointerEvent,
  PointerEventHandler,
} from "react";
import { useSortable } from "@dnd-kit/sortable";
import { CSS } from "@dnd-kit/utilities";
import type { Card, CardLabel } from "../types";
import {
  activeFlagLabel,
  cardAttachmentCount,
  cardDescriptionText,
  cardRef,
  isActiveHighLevel,
  isQueued,
} from "../utils";
import { ChecklistIcon, CommentIcon, LabelChip, PaperclipIcon } from "./Shared";

const SYNTHETIC_LABEL_RE = /^(model|session|access):/i;

/** Labels that add useful signal to compact card/list surfaces. */
export function visibleLabels(labels: Card["labels"]): CardLabel[] {
  return (labels ?? []).filter((label) => !SYNTHETIC_LABEL_RE.test(label.title.trim()));
}

interface CardTileViewProps {
  card: Card;
  onOpen: (cardId: string) => void;
  collapsed?: boolean;
  onToggleCollapse?: () => void;
  /** Unseen card in a needs-action column: blink the amber border ring. */
  needsAction?: boolean;
  overlay?: boolean;
  dragging?: boolean;
  nodeRef?: (element: HTMLElement | null) => void;
  dragHandleRef?: (element: HTMLButtonElement | null) => void;
  dragHandleProps?: HTMLAttributes<HTMLButtonElement>;
  onPointerDown?: PointerEventHandler<HTMLElement>;
  onDragHandlePointerDown?: PointerEventHandler<HTMLButtonElement>;
  style?: CSSProperties;
  selected?: boolean;
  onToggleSelect?: (cardId: string) => void;
  onModifierSelect?: (cardId: string, mode: "toggle" | "range") => void;
}

/** Selection checkbox; never starts a drag and never opens the card. */
export function SelectCheckbox({
  checked,
  label,
  onToggle,
}: {
  checked: boolean;
  label: string;
  onToggle: () => void;
}): JSX.Element {
  return (
    <button
      type="button"
      role="checkbox"
      aria-checked={checked}
      aria-label={label}
      className="kb-select-check"
      onPointerDown={(event) => {
        // Keep the card's drag sensor out of it.
        event.stopPropagation();
        event.preventDefault();
      }}
      onClick={(event) => {
        event.stopPropagation();
        event.preventDefault();
        onToggle();
      }}
    >
      {checked ? (
        <svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true" focusable="false">
          <path
            d="m3.5 8.5 3 3 6-7"
            fill="none"
            stroke="currentColor"
            strokeWidth="2"
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        </svg>
      ) : null}
    </button>
  );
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

/** Right-pointing when collapsed, rotated down when expanded. */
export function ChevronIcon({ collapsed }: { collapsed: boolean }) {
  return (
    <svg
      className={`kb-chevron${collapsed ? "" : " kb-chevron-open"}`}
      viewBox="0 0 16 16"
      width="12"
      height="12"
      aria-hidden="true"
      focusable="false"
    >
      <path
        d="M6 3.5 10.5 8 6 12.5"
        fill="none"
        stroke="currentColor"
        strokeWidth="1.6"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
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
  collapsed: collapsedProp,
  onToggleCollapse,
  needsAction,
  overlay,
  dragging,
  nodeRef,
  dragHandleRef,
  dragHandleProps,
  onPointerDown,
  onDragHandlePointerDown,
  style,
  selected,
  onToggleSelect,
  onModifierSelect,
}: CardTileViewProps) {
  const labels = visibleLabels(card.labels);
  const checklistTotal = card.checklist_total ?? card.checklist_count ?? null;
  const checklistDone = card.checklist_done ?? null;
  const commentCount = card.comment_count ?? 0;
  const active = isActiveHighLevel(card.active ?? null);
  const queued = isQueued(card.active ?? null);
  const activeFlag = activeFlagLabel(card.active ?? null);
  const ref = cardRef(card);
  const description = cardDescriptionText(card.description);
  const attachmentCount = cardAttachmentCount(card.description);
  const sessionTail = card.session_id ? card.session_id.slice(-8) : null;
  const openBlockers = (card.blocked_by ?? []).filter((link) => !link.done);
  const firstBlocker = openBlockers[0] ?? null;
  // The drag overlay always shows the full card; only real tiles collapse.
  const collapsed = !overlay && Boolean(collapsedProp);

  const openCard = () => onOpen(card.id);

  const handleClick = (event: ReactMouseEvent<HTMLElement>) => {
    if (overlay) return;
    const target = event.target as HTMLElement | null;
    if (target?.closest("button, a, select, input, textarea")) return;
    if (onModifierSelect && event.shiftKey) {
      onModifierSelect(card.id, "range");
      return;
    }
    if (onModifierSelect && (event.metaKey || event.ctrlKey)) {
      onModifierSelect(card.id, "toggle");
      return;
    }
    openCard();
  };

  const handleKeyDown = (event: ReactKeyboardEvent<HTMLElement>) => {
    if (overlay) return;
    if (event.target !== event.currentTarget) return;
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      openCard();
    }
  };

  // Touch drags start only from the grip (which stops propagation). Mouse
  // presses may start anywhere on the card, so keep the loose sensor target.
  const handlePointerDown = (event: ReactPointerEvent<HTMLElement>) => {
    if (!onPointerDown) return;
    if (event.pointerType === "touch") return;
    onPointerDown(event);
  };

  // Shared between the expanded footer and the collapsed row so the sortable
  // activator keeps working in both states.
  const dragHandle = (
    <button
      type="button"
      className="kb-drag-handle"
      ref={dragHandleRef}
      {...dragHandleProps}
      onPointerDown={
        overlay
          ? undefined
          : (event) => {
              // Keep the sensor single-firing: the article must not also start it.
              event.stopPropagation();
              onDragHandlePointerDown?.(event);
            }
      }
      onClick={(event) => event.stopPropagation()}
      aria-label={`Drag card ${card.title}`}
      title="Drag card"
    >
      <GripIcon />
    </button>
  );

  // Shared between the collapsed row and the expanded head so both offer the
  // same selection affordance (never in the drag overlay or preview clones).
  const selectCheck =
    !overlay && onToggleSelect ? (
      <SelectCheckbox
        checked={Boolean(selected)}
        label={selected ? `Deselect card ${card.title}` : `Select card ${card.title}`}
        onToggle={() => onToggleSelect(card.id)}
      />
    ) : null;

  return (
    <article
      ref={nodeRef}
      style={style}
      className={`kb-card${collapsed ? " kb-card-collapsed" : ""}${active ? " kb-card-active" : ""}${
        queued ? " kb-card-queued" : ""
      }${needsAction ? " kb-card-needs" : ""}${overlay ? " kb-card-overlay" : ""}${
        dragging ? " kb-card-dragging" : ""
      }${selected ? " kb-card-selected" : ""}`}
      role={overlay ? undefined : "button"}
      tabIndex={overlay ? undefined : 0}
      aria-roledescription={overlay ? undefined : "draggable card"}
      aria-label={`Card #${ref}: ${card.title}${active ? ` · ${activeFlag.title}` : ""}`}
      onClick={overlay ? undefined : handleClick}
      onKeyDown={overlay ? undefined : handleKeyDown}
      onPointerDown={overlay ? undefined : handlePointerDown}
    >
      {collapsed ? (
        <>
          {onToggleCollapse ? (
            <button
              type="button"
              className="kb-card-collapse"
              aria-expanded={!collapsed}
              aria-label="Expand card"
              title="Expand card"
              onClick={(event) => {
                event.stopPropagation();
                onToggleCollapse();
              }}
              onPointerDown={(event) => event.stopPropagation()}
            >
              <ChevronIcon collapsed />
            </button>
          ) : null}
          {selectCheck}
          <span className="kb-card-title" title={card.title}>
            {card.title}
          </span>
          <span className="kb-card-index kb-mono" title={`Card ${ref}`}>
            #{ref}
          </span>
          {dragHandle}
        </>
      ) : (
        <>
          <div className="kb-card-head">
            {selectCheck}
            <span className="kb-card-title" title={card.title}>
              {card.title}
            </span>
            {!overlay && onToggleCollapse ? (
              <button
                type="button"
                className="kb-card-collapse"
                aria-expanded={true}
                aria-label="Collapse card"
                title="Collapse card"
                onClick={(event) => {
                  event.stopPropagation();
                  onToggleCollapse();
                }}
                onPointerDown={(event) => event.stopPropagation()}
              >
                <ChevronIcon collapsed={false} />
              </button>
            ) : null}
          </div>

          {queued ? (
            <div className="kb-card-state">
              <span className="kb-card-queued-badge" title="Queued">
                queued
              </span>
              <span className="kb-card-index kb-mono" title={`Card ${ref}`}>
                #{ref}
              </span>
            </div>
          ) : null}

          {description ? (
            <p className="kb-card-description">{description}</p>
          ) : null}

          {labels.length ? (
            <div className="kb-card-labels">
              {labels.map((label) => (
                <LabelChip key={label.id} label={label} variant="tag" />
              ))}
            </div>
          ) : null}

          <div className="kb-card-foot">
            {firstBlocker ? (
              <span
                className="kb-card-meta kb-card-blocked"
                aria-label={`Blocked by ${firstBlocker.title}${
                  openBlockers.length > 1 ? ` (+${openBlockers.length - 1} more)` : ""
                }`}
                title={`Blocked by ${firstBlocker.title}${
                  openBlockers.length > 1 ? ` (+${openBlockers.length - 1} more)` : ""
                }`}
              >
                ⛔ {openBlockers.length}
              </span>
            ) : null}
            {attachmentCount > 0 ? (
              <span
                className="kb-card-meta"
                title={`${attachmentCount} attachment${attachmentCount === 1 ? "" : "s"}`}
              >
                <PaperclipIcon /> {attachmentCount}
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
            {!queued ? (
              <span className="kb-card-index kb-mono" title={`Card ${ref}`}>
                #{ref}
              </span>
            ) : null}
            {dragHandle}
          </div>
        </>
      )}
    </article>
  );
}

interface Props {
  card: Card;
  onOpen: (cardId: string) => void;
  collapsed?: boolean;
  onToggleCollapse?: () => void;
  needsAction?: boolean;
  dragging?: boolean;
  overlay?: boolean;
  /** Extra downward offset (px) from the cross-column insertion preview. */
  previewShift?: number;
  selected?: boolean;
  onToggleSelect?: (cardId: string) => void;
  onModifierSelect?: (cardId: string, mode: "toggle" | "range") => void;
}

/** Sortable wrapper used inside board columns. */
export function CardTile({
  card,
  onOpen,
  collapsed,
  onToggleCollapse,
  needsAction,
  dragging,
  overlay,
  previewShift,
  selected,
  onToggleSelect,
  onModifierSelect,
}: Props) {
  const sortable = useSortable({ id: card.id, data: { type: "card", listId: card.list_id } });
  const previewTransform =
    !overlay && previewShift ? `translate3d(0, ${previewShift}px, 0)` : undefined;
  const sortableTransform = overlay ? undefined : CSS.Transform.toString(sortable.transform);
  const transform = [sortableTransform, previewTransform].filter(Boolean).join(" ") || undefined;
  const style = overlay
    ? undefined
    : {
        transform,
        transition:
          previewTransform && !sortable.transition ? "transform 160ms ease" : sortable.transition,
      };

  const { onKeyDown: dragKeyDown, onPointerDown: dragPointerDown } = sortable.listeners ?? {};
  const dragHandleProps: HTMLAttributes<HTMLButtonElement> = {
    ...sortable.attributes,
    onKeyDown: dragKeyDown as KeyboardEventHandler<HTMLButtonElement> | undefined,
  };
  const pointerDown =
    typeof dragPointerDown === "function"
      ? (dragPointerDown as PointerEventHandler<HTMLElement>)
      : undefined;
  const handlePointerDown =
    typeof dragPointerDown === "function"
      ? (dragPointerDown as PointerEventHandler<HTMLButtonElement>)
      : undefined;

  return (
    <CardTileView
      card={card}
      onOpen={onOpen}
      collapsed={collapsed}
      onToggleCollapse={onToggleCollapse}
      needsAction={needsAction}
      nodeRef={overlay ? undefined : sortable.setNodeRef}
      dragHandleRef={overlay ? undefined : sortable.setActivatorNodeRef}
      dragHandleProps={overlay ? undefined : dragHandleProps}
      onPointerDown={overlay ? undefined : pointerDown}
      onDragHandlePointerDown={overlay ? undefined : handlePointerDown}
      style={style}
      overlay={overlay}
      dragging={!overlay && dragging}
      selected={selected}
      onToggleSelect={onToggleSelect}
      onModifierSelect={onModifierSelect}
    />
  );
}
