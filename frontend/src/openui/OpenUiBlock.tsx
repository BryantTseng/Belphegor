import { Component, Suspense, lazy } from "react";
import type { ReactNode } from "react";
import { OpenUiFallback } from "./OpenUiFallback";

const LazyReportOpenUi = lazy(() => import("./ReportOpenUi"));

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
    if (this.state.failed) return <OpenUiFallback source={this.props.source} />;
    return this.props.children;
  }
}

export function OpenUiBlock({ source }: { source: string }) {
  return (
    <OpenUiErrorBoundary source={source}>
      <Suspense
        fallback={
          <div className="kb-report-openui kb-openui-loading" role="status">
            Loading visual report…
          </div>
        }
      >
        <LazyReportOpenUi key={source} source={source} />
      </Suspense>
    </OpenUiErrorBoundary>
  );
}
