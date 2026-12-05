import { useEffect, useRef, useState } from "react";
import type { BoardColumn, CardLabel } from "../types";
import { useEscape } from "../hooks";
import { labelStyle } from "../utils";
import { pickableLabels, selectedLabelPayload } from "../labels";
import type { SelectedLabelPayload } from "../labels";

interface Props {
  open: boolean;
  columns: BoardColumn[];
  initialListId?: string;
  /** Board labels available to attach; synthetic/audit labels are filtered here. */
  labels: CardLabel[];
  /** Configured agent trigger label; selecting it starts a run off Backlog. */
  triggerLabel?: string | null;
  pending: boolean;
  error: unknown;
  onClose: () => void;
  onCreate: (input: {
    title: string;
    description: string;
    listId: string;
    labels: SelectedLabelPayload[];
  }) => void;
}

export function NewCardModal({
  open,
  columns,
  initialListId,
  labels,
  triggerLabel,
  pending,
  error,
  onClose,
  onCreate,
}: Props) {
  const [title, setTitle] = useState("");
  const [description, setDescription] = useState("");
  const [listId, setListId] = useState(initialListId ?? columns[0]?.id ?? "");
  const [selected, setSelected] = useState<Set<string>>(() => new Set());
  const [touched, setTouched] = useState(false);
  const titleRef = useRef<HTMLInputElement>(null);

  useEscape(open, onClose);

  useEffect(() => {
    if (!open) return;
    setTitle("");
    setDescription("");
    setTouched(false);
    setSelected(new Set());
    setListId(initialListId ?? columns[0]?.id ?? "");
    titleRef.current?.focus();
    // Intentionally not keyed on `columns`: polling refreshes its identity and
    // must not wipe a half-typed card.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, initialListId]);

  if (!open) return null;

  const trimmed = title.trim();
  const invalid = touched && !trimmed;
  const options = pickableLabels(labels);
  const triggerSelected =
    !!triggerLabel &&
    options.some((label) => label.title === triggerLabel && selected.has(label.id));

  const toggle = (id: string) => {
    setSelected((previous) => {
      const next = new Set(previous);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  return (
    <div className="kb-modal-backdrop" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div className="kb-modal" role="dialog" aria-modal="true" aria-labelledby="kb-new-card-title">
        <h2 id="kb-new-card-title">New card</h2>
        <form
          onSubmit={(event) => {
            event.preventDefault();
            setTouched(true);
            if (!trimmed || pending) return;
            onCreate({
              title: trimmed,
              description: description.trim(),
              listId,
              labels: selectedLabelPayload(labels, selected),
            });
          }}
        >
          <label className="kb-field">
            <span>Title</span>
            <input
              ref={titleRef}
              value={title}
              maxLength={200}
              onChange={(e) => setTitle(e.target.value)}
              onBlur={() => setTouched(true)}
              placeholder="Short, action-oriented title"
              aria-invalid={invalid}
            />
          </label>
          {invalid ? <div className="kb-field-error">Title is required.</div> : null}

          <label className="kb-field">
            <span>Description</span>
            <textarea
              value={description}
              rows={5}
              maxLength={20000}
              onChange={(e) => setDescription(e.target.value)}
              placeholder="Optional context for the agent…"
            />
          </label>

          <label className="kb-field">
            <span>Column</span>
            <select value={listId} onChange={(e) => setListId(e.target.value)}>
              {columns.map((column) => (
                <option key={column.id} value={column.id}>
                  {column.name}
                </option>
              ))}
            </select>
          </label>

          {options.length > 0 ? (
            <fieldset className="kb-label-picker">
              <legend>Labels</legend>
              <div className="kb-label-picker-options">
                {options.map((label) => {
                  const active = selected.has(label.id);
                  return (
                    <button
                      key={label.id}
                      type="button"
                      className={`kb-label kb-label-toggle${active ? " kb-label-selected" : ""}`}
                      style={labelStyle(label.color)}
                      aria-pressed={active}
                      aria-describedby={
                        triggerSelected && label.title === triggerLabel
                          ? "kb-label-trigger-hint"
                          : undefined
                      }
                      disabled={pending}
                      onClick={() => toggle(label.id)}
                    >
                      {label.title}
                    </button>
                  );
                })}
              </div>
              {triggerSelected ? (
                <p id="kb-label-trigger-hint" className="kb-label-picker-hint" role="status">
                  {triggerLabel} starts an agent run once this card is outside Backlog.
                </p>
              ) : null}
            </fieldset>
          ) : null}

          {error ? (
            <div className="kb-error" role="alert">
              {error instanceof Error ? error.message : "Could not create card"}
            </div>
          ) : null}

          <div className="kb-modal-actions">
            <button type="button" className="kb-btn" onClick={onClose} disabled={pending}>
              Cancel
            </button>
            <button type="submit" className="kb-btn kb-btn-primary" disabled={pending || !trimmed}>
              {pending ? "Creating…" : "Create card"}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
