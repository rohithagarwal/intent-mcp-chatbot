import type { HealthState } from "../state/chatContext";
import type { AuthSessionControls } from "../auth/Auth0Boundary";

export interface HeaderBarProps {
  health: HealthState;
  hasTurns: boolean;
  isRequestInFlight: boolean;
  capabilitiesOpen: boolean;
  capabilitiesCount: number;
  draftsOpen?: boolean;
  draftsCount?: number;
  timesheetsOpen?: boolean;
  timesheetsCount?: number;
  promptsOpen?: boolean;
  onToggleCapabilities: () => void;
  onToggleDrafts?: () => void;
  onToggleTimesheets?: () => void;
  onTogglePrompts?: () => void;
  onRefresh: () => void;
  onClearSession: () => void;
  auth?: AuthSessionControls;
}

export function HeaderBar({
  health,
  hasTurns,
  isRequestInFlight,
  capabilitiesOpen,
  capabilitiesCount,
  draftsOpen = false,
  draftsCount = 0,
  timesheetsOpen = false,
  timesheetsCount = 0,
  promptsOpen = false,
  onToggleCapabilities,
  onToggleDrafts,
  onToggleTimesheets,
  onTogglePrompts,
  onRefresh,
  onClearSession,
  auth,
}: HeaderBarProps) {
  const appTitle = health.data?.app_name || "Intent MCP Assistant";

  let healthLabel = "Connecting...";
  let healthToneClass = "status-dot--neutral";
  if (health.status === "ready" && health.data) {
    healthLabel = `Backend Healthy (v${health.data.version})`;
    healthToneClass = "status-dot--success";
  } else if (health.status === "error") {
    healthLabel = "Backend Unreachable";
    healthToneClass = "status-dot--danger";
  }

  return (
    <header className="header-bar">
      <div className="header-brand">
        <div className="header-title-row">
          <span className="brand-mark" aria-hidden="true">
            <span className="brand-mark-inner" />
          </span>
          <h1 className="header-title">{appTitle}</h1>
        </div>
        <span className="pill pill--neutral" title="Public demonstration using synthetic workplace data">
          Public Demo · Synthetic Workplace Data
        </span>
        {health.status === "error" && health.errorMessage ? (
          <p className="header-subtitle header-subtitle--warn">
            {health.errorMessage}
          </p>
        ) : null}
      </div>

      <div className="header-actions">
        <span
          className="status-indicator"
          role="status"
          aria-live="polite"
          title={health.errorMessage ?? "Stateless per query • Transcript shown in this browser session only"}
        >
          <span className={`health-dot ${healthToneClass}`} aria-hidden="true" />
          <span>{healthLabel}</span>
        </span>

        {onToggleDrafts ? (
          <button
            type="button"
            className="btn btn--sm btn--ghost"
            aria-expanded={draftsOpen}
            onClick={onToggleDrafts}
          >
            Email Drafts{draftsCount > 0 ? ` (${draftsCount})` : ""}
          </button>
        ) : null}

        {onToggleTimesheets ? (
          <button
            type="button"
            className="btn btn--sm btn--ghost"
            aria-expanded={timesheetsOpen}
            onClick={onToggleTimesheets}
          >
            Timesheets{timesheetsCount > 0 ? ` (${timesheetsCount})` : ""}
          </button>
        ) : null}

        {onTogglePrompts ? (
          <button
            type="button"
            className="btn btn--sm btn--ghost"
            aria-expanded={promptsOpen}
            onClick={onTogglePrompts}
          >
            Quick Prompts
          </button>
        ) : null}

        <button
          type="button"
          className="btn btn--sm btn--ghost"
          aria-expanded={capabilitiesOpen}
          onClick={onToggleCapabilities}
        >
          Capabilities{capabilitiesCount > 0 ? ` (${capabilitiesCount})` : ""}
        </button>

        <button
          type="button"
          className="btn btn--sm btn--ghost"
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
        {auth ? (
          <div className="auth-user-actions">
            {auth.userName ? <span className="auth-user-name">{auth.userName}</span> : null}
            <button
              type="button"
              className="btn btn--sm btn--ghost"
              onClick={() => {
                void auth.logout();
                onClearSession();
              }}
            >
              Reset Demo Session
            </button>
          </div>
        ) : null}
      </div>
    </header>
  );
}
