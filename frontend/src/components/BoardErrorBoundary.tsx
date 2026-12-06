import { Component } from "react";
import type { ErrorInfo, ReactNode } from "react";

interface Props {
  children: ReactNode;
}

interface State {
  error: Error | null;
}

/**
 * Board-level error boundary. A render crash anywhere under `BoardPage` (bad
 * payload shape, an unexpected `undefined`, etc.) would otherwise unmount the
 * whole `#board-root` and leave a blank body. Catching it here keeps the board
 * area usable with an explicit reload action.
 */
export class BoardErrorBoundary extends Component<Props, State> {
  state: State = { error: null };

  static getDerivedStateFromError(error: Error): State {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    console.error("kanban board crashed", error, info);
  }

  private reloadBoard = () => {
    window.location.reload();
  };

  render() {
    const { error } = this.state;
    if (!error) return this.props.children;

    return (
      <div className="kb-board">
        <div className="kb-shell-main">
          <section role="alert" aria-live="assertive">
            <h2>The board hit an error</h2>
            <div className="kb-error">
              <span>{error.message || "Unexpected error"}</span>
            </div>
            <p className="kb-muted">
              Your data is still safe on the server. Reload the board to reconnect
              and keep working.
            </p>
            <button type="button" className="kb-btn kb-btn-primary" onClick={this.reloadBoard}>
              Reload board
            </button>
          </section>
        </div>
      </div>
    );
  }
}
