import type { ChatTurn } from "../types/chat";
import { MessageBubble } from "./MessageBubble";

const STARTER_QUERIES = [
  "Show all active projects",
  "Search leave policy documents",
  "Show engineering department details",
  "Compare active projects with allocation policy",
] as const;

export interface ChatTimelineProps {
  turns: ChatTurn[];
  inFlight: {
    active: boolean;
    activeRequestId: string | null;
  };
  onStarterSelect: (query: string) => void;
  onStopWaiting: () => void;
  onRetryQuery: (query: string) => void;
  onPrefillDraft: (query: string) => void;
}

export function ChatTimeline({
  turns,
  inFlight,
  onStarterSelect,
  onStopWaiting,
  onRetryQuery,
  onPrefillDraft,
}: ChatTimelineProps) {
  return (
    <div className="chat-timeline" role="log" aria-label="Conversation transcript">
      {turns.length === 0 ? (
        <section className="chat-empty-state" aria-label="Welcome">
          <h2 className="chat-empty-title">Ask a question to start</h2>
          <p className="chat-empty-copy">
            Each query is validated, classified by intent, routed through
            enabled backend skills and guardrails, and answered independently
            without backend conversational memory.
          </p>
          <div className="starter-grid">
            {STARTER_QUERIES.map((prompt) => (
              <button
                key={prompt}
                type="button"
                className="starter-chip"
                disabled={inFlight.active}
                onClick={() => onStarterSelect(prompt)}
              >
                {prompt}
              </button>
            ))}
          </div>
        </section>
      ) : (
        turns.map((turn) => (
          <MessageBubble
            key={turn.id}
            turn={turn}
            isRequestInFlight={inFlight.active}
            onRetryQuery={onRetryQuery}
            onPrefillDraft={onPrefillDraft}
          />
        ))
      )}

      {inFlight.active ? (
        <div className="loading-bubble" role="status" aria-live="polite">
          <span>
            Waiting for backend response...{" "}
            {inFlight.activeRequestId ? (
              <code>({inFlight.activeRequestId})</code>
            ) : null}
          </span>
          <button
            type="button"
            className="btn btn--sm btn--danger-outline"
            onClick={onStopWaiting}
          >
            Stop waiting
          </button>
        </div>
      ) : null}
    </div>
  );
}
