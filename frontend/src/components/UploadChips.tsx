import type { ReactNode } from "react";

export interface UploadChipItem {
  key: string;
  name: string;
  previewUrl?: string;
  status?: string;
}

/**
 * Compact list of in-flight uploads shared by the comment composer and the
 * description editor. Thumbnails are object URLs owned by the composer hook,
 * which revokes them once an upload settles.
 */
export function UploadChips({
  uploads,
  label,
  onRemove,
}: {
  uploads: UploadChipItem[];
  label: string;
  onRemove?: (key: string) => void;
}): ReactNode {
  if (uploads.length === 0) return null;
  return (
    <ul className="kb-upload-list" aria-label={label}>
      {uploads.map((upload) => (
        <li key={upload.key} className="kb-upload-chip">
          {upload.previewUrl ? (
            <img className="kb-upload-thumb" src={upload.previewUrl} alt="" />
          ) : (
            <span className="kb-upload-icon" aria-hidden="true">📎</span>
          )}
          <span className="kb-upload-name" title={upload.name}>{upload.name}</span>
          <span className="kb-upload-status">{upload.status ?? "uploading…"}</span>
          {onRemove ? (
            <button
              type="button"
              className="kb-upload-remove"
              onClick={() => onRemove(upload.key)}
              aria-label={`Remove ${upload.name}`}
              title={`Remove ${upload.name}`}
            >
              ✕
            </button>
          ) : null}
        </li>
      ))}
    </ul>
  );
}
