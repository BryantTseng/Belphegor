import { useEffect, useRef, useState } from "react";
import type { ClipboardEvent, DragEvent } from "react";
import type { BoardColumn, Card, CardLabel } from "../types";
import { useEscape } from "../hooks";
import { collectClipboardFiles, insertMarkdownAt, isFileDrag, labelStyle } from "../utils";
import { isImmutableLabel, pickableLabels, selectedLabelPayload } from "../labels";
import type { SelectedLabelPayload } from "../labels";
import { LabelEditor } from "./LabelEditor";
import { SelectMenu } from "./SelectMenu";
import { UploadChips } from "./UploadChips";

interface QueuedFile {
  key: string;
  file: File;
  name: string;
  previewUrl?: string;
}

function revokePreviews(files: readonly QueuedFile[]): void {
  for (const entry of files) {
    if (entry.previewUrl) URL.revokeObjectURL(entry.previewUrl);
  }
}

interface Props {
  open: boolean;
  columns: BoardColumn[];
  /** Existing board cards selectable as blockers for the new card. */
  cards: Card[];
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
    blockerIds: string[];
    /** Images/files queued in the modal; uploaded after the card exists. */
    files: File[];
  }) => void;
  /** Rename/recolor a board label from the picker. */
  onLabelSave: (
    labelId: string,
    patch: { title?: string; color?: string | null },
  ) => Promise<unknown>;
  /** Delete a board label from the picker. */
  onLabelDelete: (labelId: string) => Promise<unknown>;
}

export function NewCardModal({
  open,
  columns,
  cards,
  initialListId,
  labels,
  triggerLabel,
  pending,
  error,
  onClose,
  onCreate,
  onLabelSave,
  onLabelDelete,
}: Props) {
  const [title, setTitle] = useState("");
  const [description, setDescription] = useState("");
  const [listId, setListId] = useState(initialListId ?? columns[0]?.id ?? "");
  const [selected, setSelected] = useState<Set<string>>(() => new Set());
  const [blockerIds, setBlockerIds] = useState<string[]>([]);
  const [newLabel, setNewLabel] = useState("");
  const [editingLabel, setEditingLabel] = useState<CardLabel | null>(null);
  const [touched, setTouched] = useState(false);
  const [files, setFiles] = useState<QueuedFile[]>([]);
  const [dragging, setDragging] = useState(false);
  const [caret, setCaret] = useState<number | null>(null);
  const titleRef = useRef<HTMLInputElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const filesRef = useRef<QueuedFile[]>(files);

  useEffect(() => {
    filesRef.current = files;
  }, [files]);

  // Revoke every preview URL still alive when the modal unmounts.
  useEffect(() => () => revokePreviews(filesRef.current), []);

  useEscape(open, onClose);

  // Restore the caret after a mixed paste inserts text into the controlled textarea.
  useEffect(() => {
    if (caret == null) return;
    const el = textareaRef.current;
    if (el) {
      el.focus();
      el.setSelectionRange(caret, caret);
    }
    setCaret(null);
  }, [caret, description]);

  useEffect(() => {
    // Closing (and reopening) always discards the queued files and previews.
    revokePreviews(filesRef.current);
    setFiles((previous) => (previous.length > 0 ? [] : previous));
    setDragging(false);
    setBlockerIds([]);
    if (!open) return;
    setTitle("");
    setDescription("");
    setTouched(false);
    setSelected(new Set());
    setNewLabel("");
    setEditingLabel(null);
    setListId(initialListId ?? columns[0]?.id ?? "");
    titleRef.current?.focus();
    // Intentionally not keyed on `columns`: polling refreshes its identity and
    // must not wipe a half-typed card.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, initialListId]);

  if (!open) return null;

  const addFiles = (incoming: File[]) => {
    if (incoming.length === 0) return;
    const queued = incoming.map((file) => ({
      key: `${file.name}-${file.size}-${file.lastModified}-${Math.random().toString(36).slice(2)}`,
      file,
      name: file.name,
      previewUrl: file.type.startsWith("image/") ? URL.createObjectURL(file) : undefined,
    }));
    setFiles((previous) => [...previous, ...queued]);
  };

  const removeFile = (key: string) => {
    const target = files.find((entry) => entry.key === key);
    if (target?.previewUrl) URL.revokeObjectURL(target.previewUrl);
    setFiles((previous) => previous.filter((entry) => entry.key !== key));
  };

  const onPaste = (event: ClipboardEvent<HTMLTextAreaElement>) => {
    const clipboard = event.clipboardData;
    if (!clipboard) return;
    const pastedFiles = collectClipboardFiles(clipboard);
    if (pastedFiles.length === 0) return;
    event.preventDefault();
    // A mixed clipboard (e.g. a copied caption plus a screenshot) still has text.
    const pastedText = clipboard.getData("text/plain");
    if (pastedText) {
      const el = event.currentTarget;
      const inserted = insertMarkdownAt(
        description,
        pastedText,
        el.selectionStart,
        el.selectionEnd,
      );
      setDescription(inserted.value);
      setCaret(inserted.caret);
    }
    addFiles(pastedFiles);
  };

  const trimmed = title.trim();
  const invalid = touched && !trimmed;
  const options = pickableLabels(labels);
  const triggerSelected =
    !!triggerLabel &&
    options.some((label) => label.title === triggerLabel && selected.has(label.id));
  const blockerSet = new Set(blockerIds);
  const selectedBlockers = blockerIds
    .map((id) => cards.find((card) => card.id === id))
    .filter((card): card is Card => card !== undefined);
  const blockerOptions = [
    { id: "", label: "Add a blocker…" },
    ...cards
      .filter((card) => !blockerSet.has(card.id))
      .map((card) => ({ id: card.id, label: card.title, title: card.list_name })),
  ];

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
          className={dragging ? "kb-composer-dragging" : undefined}
          onSubmit={(event) => {
            event.preventDefault();
            setTouched(true);
            if (!trimmed || pending) return;
            const chosen = selectedLabelPayload(labels, selected);
            const extra = newLabel.trim();
            if (
              extra &&
              !chosen.some((label) => label.title.toLowerCase() === extra.toLowerCase())
            ) {
              chosen.push({ title: extra });
            }
            onCreate({
              title: trimmed,
              description: description.trim(),
              listId,
              labels: chosen,
              blockerIds,
              files: files.map((entry) => entry.file),
            });
          }}
          onDragOver={(event: DragEvent<HTMLFormElement>) => {
            if (!isFileDrag(event.dataTransfer?.types)) return;
            event.preventDefault();
            setDragging(true);
          }}
          onDragLeave={(event) => {
            if (event.currentTarget.contains(event.relatedTarget as Node | null)) return;
            setDragging(false);
          }}
          onDrop={(event) => {
            if (!isFileDrag(event.dataTransfer?.types)) return;
            event.preventDefault();
            setDragging(false);
            addFiles(Array.from(event.dataTransfer.files));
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
              ref={textareaRef}
              value={description}
              rows={5}
              maxLength={20000}
              onChange={(e) => setDescription(e.target.value)}
              onPaste={onPaste}
              placeholder="Optional context for the agent… (paste or drop images)"
            />
          </label>

          <input
            ref={fileInputRef}
            type="file"
            multiple
            hidden
            onChange={(event) => {
              const chosen = event.target.files;
              if (chosen && chosen.length > 0) addFiles(Array.from(chosen));
              event.target.value = "";
            }}
          />
          {files.length > 0 ? (
            <UploadChips
              uploads={files.map((entry) => ({
                key: entry.key,
                name: entry.name,
                previewUrl: entry.previewUrl,
                status: "uploads on create",
              }))}
              label="Queued attachments"
              onRemove={pending ? undefined : removeFile}
            />
          ) : null}
          <div className="kb-composer-tools">
            <button
              type="button"
              className="kb-btn kb-btn-ghost kb-btn-sm"
              onClick={() => fileInputRef.current?.click()}
              disabled={pending}
              title="Attach files (paste or drop also works)"
            >
              Attach
            </button>
            <span className="kb-muted">Images are uploaded after the card is created.</span>
          </div>

          <div className="kb-field">
            <span>Column</span>
            <SelectMenu
              value={listId}
              onChange={setListId}
              options={columns.map((column) => ({ id: column.id, label: column.name }))}
              ariaLabel="Column"
            />
          </div>

          {options.length > 0 ? (
            <fieldset className="kb-label-picker">
              <legend>Labels</legend>
              <div className="kb-label-picker-options">
                {options.map((label) => {
                  const active = selected.has(label.id);
                  return (
                    <span key={label.id} className="kb-label-chip">
                      <button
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
                      {isImmutableLabel(label.title, triggerLabel) ? null : (
                        <button
                          type="button"
                          className="kb-label-edit"
                          aria-label={`Edit ${label.title}`}
                          title={`Edit ${label.title}`}
                          disabled={pending}
                          onClick={() => setEditingLabel(label)}
                        >
                          ✎
                        </button>
                      )}
                    </span>
                  );
                })}
              </div>
              {editingLabel ? (
                <LabelEditor
                  key={editingLabel.id}
                  label={editingLabel}
                  pending={pending}
                  onSave={onLabelSave}
                  onDelete={onLabelDelete}
                  onClose={() => setEditingLabel(null)}
                />
              ) : null}
              {triggerSelected ? (
                <p id="kb-label-trigger-hint" className="kb-label-picker-hint" role="status">
                  {triggerLabel} starts an agent run once this card is outside Backlog.
                </p>
              ) : null}
            </fieldset>
          ) : null}

          <div className="kb-field">
            <span>Blocked by</span>
            {selectedBlockers.length > 0 ? (
              <ul className="kb-deps-list" aria-label="Selected blockers">
                {selectedBlockers.map((card) => (
                  <li key={card.id} className={`kb-dep${card.done ? " kb-dep-done" : ""}`}>
                    <span className="kb-dep-title" title={card.title}>
                      {card.title}
                    </span>
                    <span className="kb-dep-list">{card.list_name}</span>
                    <button
                      type="button"
                      className="kb-btn kb-btn-ghost kb-btn-sm"
                      aria-label={`Remove blocker ${card.title}`}
                      title="Remove this blocker"
                      disabled={pending}
                      onClick={() =>
                        setBlockerIds((previous) => previous.filter((id) => id !== card.id))
                      }
                    >
                      ×
                    </button>
                  </li>
                ))}
              </ul>
            ) : null}
            <SelectMenu
              className="kb-dep-picker"
              value=""
              options={blockerOptions}
              disabled={pending || blockerOptions.length <= 1}
              onChange={(id) => {
                if (!id) return;
                setBlockerIds((previous) =>
                  previous.includes(id) ? previous : [...previous, id],
                );
              }}
              ariaLabel="Add a blocker"
              title="Add a card that blocks this one"
            />
          </div>

          <label className="kb-field kb-label-new">
            <span>New label (optional)</span>
            <input
              type="text"
              value={newLabel}
              maxLength={128}
              placeholder="Type a label name"
              disabled={pending}
              onChange={(event) => setNewLabel(event.target.value)}
            />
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
