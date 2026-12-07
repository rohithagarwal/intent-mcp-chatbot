import type { HealthState } from "../state/chatContext";

export interface HeaderBarProps {
  health: HealthState;
  hasTurns: boolean;
  isRequestInFlight: boolean;
  onRefresh: () => void;
  onClearSession: () => void;
}

export function HeaderBar({
  health,
  hasTurns,
  isRequestInFlight,
  onRefresh,
  onClearSession,
}: HeaderBarProps) {
  const appTitle = health.data?.app_name || "Intent MCP Chatbot";

  let healthLabel = "Checking backend...";
  let healthToneClass = "pill--neutral";
  if (health.status === "ready" && health.data) {
    healthLabel = `Backend Healthy (v${health.data.version})`;
    healthToneClass = "pill--success";
  } else if (health.status === "error") {
    healthLabel = "Backend Unreachable";
    healthToneClass = "pill--danger";
  }

  return (
    <header className="header-bar">
      <div className="header-brand">
        <div className="header-title-row">
          <h1 className="header-title">{appTitle}</h1>
          {health.data?.environment ? (
            <span className="pill pill--info pill--mono">
              {health.data.environment}
            </span>
          ) : null}
        </div>
        <p className="header-subtitle">
          {health.status === "error" && health.errorMessage && health.coldStartMaxAttempts > 0
            ? health.errorMessage
            : "Stateless per query • Transcript shown in this browser session only"}
        </p>
      </div>

      <div className="header-actions">
        <span
          className={`pill ${healthToneClass}`}
          role="status"
          aria-live="polite"
          title={health.errorMessage ?? undefined}
        >
          <span className="health-dot" aria-hidden="true" />
          {healthLabel}
        </span>

        <button
          type="button"
          className="btn btn--sm"
          onClick={onRefresh}
          disabled={health.status === "loading"}
        >
          {health.status === "error" ? "Retry connection" : "Refresh status"}
        </button>

        <button
          type="button"
          className="btn btn--sm"
          onClick={onClearSession}
          disabled={!hasTurns || isRequestInFlight}
        >
          Clear transcript
        </button>
      </div>
    </header>
  );
}
