import type { ChatTurn } from "../types/chat";

export type AssistantErrorTurn = Extract<ChatTurn, { role: "assistant_error" }>;

export interface ErrorBannerProps {
  turn: AssistantErrorTurn;
  isRequestInFlight: boolean;
  onRetryQuery: (query: string) => void;
}

const ERROR_TITLES: Record<AssistantErrorTurn["code"], string> = {
  VALIDATION_ERROR: "Invalid Query (HTTP 422)",
  UNAUTHORIZED: "Authentication Required (HTTP 401)",
  FORBIDDEN: "Verification Required (HTTP 403)",
  RATE_LIMITED: "Rate Limit Exceeded (HTTP 429)",
  TIMEOUT: "Gateway Timeout (HTTP 504)",
  UPSTREAM_ERROR: "Upstream Provider Error (HTTP 502)",
  SERVICE_UNAVAILABLE: "Backend Service Unavailable (HTTP 503)",
  SERVER_ERROR: "Server Error",
  CONTRACT_MISMATCH: "Unexpected Response Contract",
  NETWORK_ERROR: "Network Error",
  WAIT_ABORTED: "Stopped Waiting in Browser",
};

export function ErrorBanner({
  turn,
  isRequestInFlight,
  onRetryQuery,
}: ErrorBannerProps) {
  const title = ERROR_TITLES[turn.code];
  const tone = turn.code === "WAIT_ABORTED" ? "tone--partial" : "tone--failed";

  return (
    <div className={`error-banner ${tone}`} role="alert">
      <div className="error-banner-header">
        <p className="error-banner-title">{title}</p>
        {turn.httpStatus !== null ? (
          <span className="pill pill--mono pill--neutral">
            HTTP {turn.httpStatus}
          </span>
        ) : null}
      </div>

      <p className="error-banner-detail">{turn.message}</p>

      <div>
        <button
          type="button"
          className="btn btn--sm"
          disabled={isRequestInFlight}
          onClick={() => onRetryQuery(turn.failedQuery)}
        >
          Retry query
        </button>
      </div>
    </div>
  );
}
