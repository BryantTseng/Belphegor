import { Component, Suspense, lazy } from "react";
import type { ReactNode } from "react";

const LazyReportOpenUi = lazy(() => import("./ReportOpenUi"));

function RawOpenUiBlock({ source }: { source: string }) {
  return (
    <pre className="kb-openui-raw">
      <code>{source}</code>
    </pre>
  );
}

interface BoundaryProps {
  source: string;
  children: ReactNode;
}

class OpenUiErrorBoundary extends Component<BoundaryProps, { failed: boolean }> {
  state = { failed: false };

  static getDerivedStateFromError(): { failed: boolean } {
    return { failed: true };
  }

  componentDidUpdate(prevProps: BoundaryProps) {
    if (this.state.failed && prevProps.source !== this.props.source) {
      this.setState({ failed: false });
    }
  }

  render() {
    if (this.state.failed) return <RawOpenUiBlock source={this.props.source} />;
    return this.props.children;
  }
}

export function OpenUiBlock({ source }: { source: string }) {
  return (
    <section className="kb-report-openui" aria-label="OpenUI report block">
      <OpenUiErrorBoundary source={source}>
        <Suspense
          fallback={
            <div className="kb-openui-loading" role="status">
              Loading visual report…
            </div>
          }
        >
          <LazyReportOpenUi key={source} source={source} />
        </Suspense>
      </OpenUiErrorBoundary>
    </section>
  );
}
