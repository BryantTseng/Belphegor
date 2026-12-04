import { useEffect, useRef, useState } from "react";
import type { BoardColumn } from "../types";
import { useEscape } from "../hooks";

interface Props {
  open: boolean;
  columns: BoardColumn[];
  initialListId?: string;
  pending: boolean;
  error: unknown;
  onClose: () => void;
  onCreate: (input: { title: string; description: string; listId: string }) => void;
}

export function NewCardModal({
  open,
  columns,
  initialListId,
  pending,
  error,
  onClose,
  onCreate,
}: Props) {
  const [title, setTitle] = useState("");
  const [description, setDescription] = useState("");
  const [listId, setListId] = useState(initialListId ?? columns[0]?.id ?? "");
  const [touched, setTouched] = useState(false);
  const titleRef = useRef<HTMLInputElement>(null);

  useEscape(open, onClose);

  useEffect(() => {
    if (!open) return;
    setTitle("");
    setDescription("");
    setTouched(false);
    setListId(initialListId ?? columns[0]?.id ?? "");
    titleRef.current?.focus();
    // Intentionally not keyed on `columns`: polling refreshes its identity and
    // must not wipe a half-typed card.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, initialListId]);

  if (!open) return null;

  const trimmed = title.trim();
  const invalid = touched && !trimmed;

  return (
    <div className="kb-modal-backdrop" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div className="kb-modal" role="dialog" aria-modal="true" aria-labelledby="kb-new-card-title">
        <h2 id="kb-new-card-title">New card</h2>
        <form
          onSubmit={(event) => {
            event.preventDefault();
            setTouched(true);
            if (!trimmed || pending) return;
            onCreate({ title: trimmed, description: description.trim(), listId });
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
