interface Props {
  onReload: () => void;
  onDismiss: () => void;
}

/**
 * Compact notice shown when the bridge serves a newer board build than the one
 * this tab loaded. Purely presentational: the page owns detection, persistence
 * and the reload decision.
 */
export function UpdateBanner({ onReload, onDismiss }: Props) {
  return (
    <div className="kb-update-banner" role="status">
      <span className="kb-update-banner-text">
        Board updated — reload to get the new build
      </span>
      <button
        type="button"
        className="kb-update-banner-reload"
        onClick={onReload}
        aria-label="Reload the board to get the new build"
      >
        Reload
      </button>
      <button
        type="button"
        className="kb-update-banner-dismiss"
        onClick={onDismiss}
        aria-label="Dismiss the update notice"
      >
        ×
      </button>
    </div>
  );
}
