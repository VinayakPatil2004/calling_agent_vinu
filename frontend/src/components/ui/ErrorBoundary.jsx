import React from "react";
import { AlertTriangle, Home, RefreshCw } from "lucide-react";

export class ErrorBoundary extends React.Component {
  constructor(props) {
    super(props);
    this.state = { hasError: false };
    this.handleReset = this.handleReset.bind(this);
    this.handleNavigateHome = this.handleNavigateHome.bind(this);
  }

  static getDerivedStateFromError() {
    return { hasError: true };
  }

  componentDidCatch() {
    // Log minimal diagnostic notice only; never expose stack traces, tokens, or API payloads
    if (typeof console !== "undefined" && typeof console.warn === "function") {
      console.warn("[CityLinc Admin] UI render error caught by ErrorBoundary.");
    }
  }

  componentDidUpdate(prevProps) {
    if (this.state.hasError && prevProps.resetKey !== this.props.resetKey) {
      this.setState({ hasError: false });
    }
  }

  handleReset() {
    this.setState({ hasError: false });
    if (typeof this.props.onReset === "function") {
      this.props.onReset();
    }
  }

  handleNavigateHome() {
    this.setState({ hasError: false });
    if (typeof this.props.onNavigateHome === "function") {
      this.props.onNavigateHome();
    }
  }

  render() {
    if (!this.state.hasError) {
      return this.props.children;
    }

    const title = this.props.fallbackTitle || "Unable to display this section";
    const description =
      this.props.fallbackMessage ||
      "A rendering error interrupted this view. Your session and navigation remain active—retry this section or switch to another module.";

    return (
      <div className="p-6 max-w-xl mx-auto my-8">
        <div
          role="alert"
          className="card p-6 space-y-4"
          style={{
            borderColor: "rgba(200, 75, 75, 0.3)",
            background: "var(--color-surface-card)",
          }}
        >
          <div className="flex items-start gap-3">
            <div
              className="p-2 rounded-lg shrink-0"
              style={{
                background: "var(--color-danger-subtle)",
                color: "var(--color-danger)",
              }}
            >
              <AlertTriangle className="size-5" />
            </div>
            <div className="min-w-0 space-y-1">
              <h2
                className="text-[16px] font-bold heading-tight"
                style={{ color: "var(--color-text-primary)" }}
              >
                {title}
              </h2>
              <p
                className="text-[13px] leading-relaxed"
                style={{ color: "var(--color-text-secondary)" }}
              >
                {description}
              </p>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2.5 pt-1">
            <button
              type="button"
              onClick={this.handleReset}
              className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-md text-[13px] font-semibold text-white focus-ring btn-press"
              style={{ background: "var(--color-accent)" }}
            >
              <RefreshCw className="size-3.5" />
              Try Again
            </button>
            {typeof this.props.onNavigateHome === "function" && (
              <button
                type="button"
                onClick={this.handleNavigateHome}
                className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-md text-[13px] font-semibold border bg-white focus-ring"
                style={{
                  borderColor: "var(--color-border-strong)",
                  color: "var(--color-text-primary)",
                }}
              >
                <Home className="size-3.5" />
                Return to Overview
              </button>
            )}
          </div>
        </div>
      </div>
    );
  }
}

export default ErrorBoundary;
