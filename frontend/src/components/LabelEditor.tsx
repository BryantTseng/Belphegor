import { useState } from "react";
import type { CardLabel } from "../types";
import { BOARD_LABEL_COLORS, labelColorHex } from "../utils";
import { ConfirmDialog } from "./ConfirmDialog";
import { SelectMenu } from "./SelectMenu";

/** Palette name -> hex, deduped so legacy aliases never share a menu id. */
const COLOR_OPTIONS = [
  { id: "", label: "No color" },
  ...Object.entries(BOARD_LABEL_COLORS)
    .filter(([, hex], index, all) => all.findIndex(([, other]) => other === hex) === index)
    .map(([name, hex]) => ({ id: hex, label: name, color: hex })),
];

interface Props {
  label: CardLabel;
  pending: boolean;
  onSave: (
    labelId: string,
    patch: { title?: string; color?: string | null },
  ) => Promise<unknown>;
  onDelete: (labelId: string) => Promise<unknown>;
  onClose: () => void;
}

/**
 * Inline rename/recolor/delete form for a board label. Rendered under a label
 * picker, so it stays a compact row; the destructive confirm reuses the modal.
 */
export function LabelEditor({ label, pending, onSave, onDelete, onClose }: Props) {
  const storedHex = labelColorHex(label.color);
  const [title, setTitle] = useState(label.title);
  const [hex, setHex] = useState(storedHex ?? "");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [confirming, setConfirming] = useState(false);

  const trimmed = title.trim();
  const waiting = pending || busy;
  const titleChanged = trimmed.length > 0 && trimmed !== label.title;
  // An uncolored label shows "" and picking a palette entry is a change.
  const colorChanged = hex !== (storedHex ?? "");
  const canSave = !waiting && trimmed.length > 0 && (titleChanged || colorChanged);

  const submit = async () => {
    if (!canSave) return;
    setBusy(true);
    setError(null);
    try {
      await onSave(label.id, {
        ...(titleChanged ? { title: trimmed } : {}),
        // "" is the backend's clear-the-color value; null is rejected as non-string.
        ...(colorChanged ? { color: hex } : {}),
      });
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not update label");
    } finally {
      setBusy(false);
    }
  };

  const remove = async () => {
    setBusy(true);
    setError(null);
    try {
      await onDelete(label.id);
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not delete label");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="kb-label-editor" role="group" aria-label={`Edit label ${label.title}`}>
      <div className="kb-label-editor-fields">
        <input
          type="text"
          value={title}
          maxLength={128}
          aria-label="Label name"
          disabled={waiting}
          onChange={(event) => setTitle(event.target.value)}
          onKeyDown={(event) => {
            // Enter saves; the editor sits inside the new-card <form>, so it
            // cannot own a <form> of its own.
            if (event.key === "Enter") {
              event.preventDefault();
              void submit();
            }
          }}
        />
        <SelectMenu
          value={hex}
          options={COLOR_OPTIONS}
          onChange={setHex}
          ariaLabel="Label color"
          disabled={waiting}
        />
        <button
          type="button"
          className="kb-btn kb-btn-primary kb-btn-sm"
          disabled={!canSave}
          onClick={() => void submit()}
        >
          Save
        </button>
        <button
          type="button"
          className="kb-btn kb-btn-ghost kb-btn-sm"
          disabled={waiting}
          onClick={() => setConfirming(true)}
        >
          Delete
        </button>
        <button
          type="button"
          className="kb-btn kb-btn-ghost kb-btn-sm"
          disabled={waiting}
          onClick={onClose}
        >
          Cancel
        </button>
      </div>
      {error && !confirming ? (
        <p className="kb-error" role="alert">
          {error}
        </p>
      ) : null}
      <ConfirmDialog
        open={confirming}
        title="Delete label?"
        body={`“${label.title}” is removed from every card on this board.`}
        confirmLabel="Delete"
        pending={waiting}
        error={error}
        onConfirm={() => void remove()}
        onClose={() => setConfirming(false)}
      />
    </div>
  );
}
