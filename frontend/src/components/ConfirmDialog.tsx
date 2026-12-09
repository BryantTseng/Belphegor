import { useEffect, useRef } from "react";
import { useEscape } from "../hooks";

interface Props {
  open: boolean;
  title: string;
  body: string;
  confirmLabel: string;
  pending: boolean;
  /** Mutation error shown inside the dialog; the dialog stays open on failure. */
  error?: unknown;
  onConfirm: () => void;
  onClose: () => void;
}

/**
 * Generic destructive-action confirmation. Cloned from `NewCardModal` so it
 * shares the modal chrome; the Cancel button takes focus on open because the
 * confirm action is destructive.
 */
export function ConfirmDialog({
  open,
  title,
  body,
  confirmLabel,
  pending,
  error,
  onConfirm,
  onClose,
}: Props) {
  const cancelRef = useRef<HTMLButtonElement>(null);

  useEscape(open, onClose);

  useEffect(() => {
    if (!open) return;
    cancelRef.current?.focus();
  }, [open]);

  if (!open) return null;

  return (
    <div
      className="kb-modal-backdrop"
      onMouseDown={(event) => event.target === event.currentTarget && onClose()}
    >
      <div
        className="kb-modal kb-confirm"
        role="dialog"
        aria-modal="true"
        aria-labelledby="kb-confirm-title"
        aria-describedby="kb-confirm-body"
      >
        <h2 id="kb-confirm-title">{title}</h2>
        <p id="kb-confirm-body" className="kb-confirm-body">
          {body}
        </p>
        {error ? (
          <div className="kb-field-error" role="alert">
            {error instanceof Error ? error.message : "Could not delete card"}
          </div>
        ) : null}
        <div className="kb-modal-actions">
          <button
            ref={cancelRef}
            type="button"
            className="kb-btn"
            onClick={onClose}
            disabled={pending}
          >
            Cancel
          </button>
          <button
            type="button"
            className="kb-btn kb-btn-danger"
            onClick={onConfirm}
            disabled={pending}
          >
            {pending ? "Deleting…" : confirmLabel}
          </button>
        </div>
      </div>
    </div>
  );
}
