import type { ChatTurn } from "../types/chat";
import { MessageBubble } from "./MessageBubble";

const STARTER_QUERIES = [
  {
    title: "Project portfolio",
    prompt: "Show all active projects",
  },
  {
    title: "Policy lookup",
    prompt: "Search leave policy documents",
  },
  {
    title: "Department directory",
    prompt: "Show engineering department details",
  },
  {
    title: "Compliance check",
    prompt: "Compare active projects with allocation policy",
  },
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
            Look up employees, projects, tasks, or policy documents. Each
            question is answered independently from verified workspace sources.
          </p>
          <div className="starter-grid">
            {STARTER_QUERIES.map((item) => (
              <button
                key={item.prompt}
                type="button"
                className="starter-chip"
                disabled={inFlight.active}
                onClick={() => onStarterSelect(item.prompt)}
              >
                <span className="starter-chip-title">{item.title}</span>
                <span className="starter-chip-prompt">{item.prompt}</span>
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
          <span className="loading-status-text">
            <span className="loading-pulse" aria-hidden="true" />
            Generating response...
          </span>
          <button
            type="button"
            className="btn btn--sm"
            onClick={onStopWaiting}
          >
            Stop waiting
          </button>
        </div>
      ) : null}
    </div>
  );
}
