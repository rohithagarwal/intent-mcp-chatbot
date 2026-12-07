import type { FormEvent, KeyboardEvent } from "react";
import { MAX_QUERY_LENGTH } from "../utils/queryValidation";
import { TurnstileWidget } from "./TurnstileWidget";

export interface ChatComposerProps {
  draftQuery: string;
  validationError: string | null;
  isRequestInFlight: boolean;
  turnstileSiteKey?: string;
  turnstileResetKey?: number;
  onTurnstileTokenChange?: (token: string | null) => void;
  onDraftChange: (value: string) => void;
  onSubmit: (rawQuery: string) => void;
  onStopWaiting: () => void;
}

export function ChatComposer({
  draftQuery,
  validationError,
  isRequestInFlight,
  turnstileSiteKey,
  turnstileResetKey = 0,
  onTurnstileTokenChange,
  onDraftChange,
  onSubmit,
  onStopWaiting,
}: ChatComposerProps) {
  const charCount = draftQuery.length;
  const overLimit = charCount > MAX_QUERY_LENGTH;

  const handleSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!isRequestInFlight) {
      onSubmit(draftQuery);
    }
  };

  const handleKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      if (!isRequestInFlight) {
        onSubmit(draftQuery);
      }
    }
  };

  return (
    <div className="composer-container">
      <form className="composer-form" onSubmit={handleSubmit}>
        <label htmlFor="chat-query-input" className="sidebar-note">
          Enter a self-contained question (Enter to send, Shift+Enter for new line)
        </label>
        <textarea
          id="chat-query-input"
          className="composer-textarea"
          value={draftQuery}
          onChange={(e) => onDraftChange(e.target.value)}
          onKeyDown={handleKeyDown}
          placeholder="Ask about employees, projects, tasks, customer activity, or policy documents..."
          disabled={isRequestInFlight}
          rows={3}
        />

        {validationError ? (
          <p className="composer-error" role="alert">
            {validationError}
          </p>
        ) : null}

        {onTurnstileTokenChange ? (
          <TurnstileWidget
            siteKey={turnstileSiteKey}
            resetKey={turnstileResetKey}
            onTokenChange={onTurnstileTokenChange}
          />
        ) : null}

        <div className="composer-footer">
          <div className="composer-hints">
            <span className={overLimit ? "composer-error" : undefined}>
              {charCount} / {MAX_QUERY_LENGTH} characters
            </span>
          </div>

          <div className="composer-buttons">
            {isRequestInFlight ? (
              <button
                type="button"
                className="btn btn--danger-outline"
                onClick={onStopWaiting}
              >
                Stop waiting
              </button>
            ) : null}

            <button
              type="submit"
              className="btn btn--primary"
              disabled={isRequestInFlight}
            >
              Send
            </button>
          </div>
        </div>
      </form>
    </div>
  );
}
