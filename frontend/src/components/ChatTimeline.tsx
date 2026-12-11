import type { ChatTurn } from "../types/chat";
import { MessageBubble } from "./MessageBubble";

const STARTER_QUERIES = [
  {
    title: "Ask the Workplace Assistant",
    prompt: "Show all active projects and their owners",
    action: "query" as const,
  },
  {
    title: "Draft an Email",
    prompt: "Draft an email to Rohit Sharma about the delayed NextGen Gateway v2 project",
    action: "query" as const,
  },
  {
    title: "Generate a Report",
    prompt: "Generate a PDF report of delayed projects",
    action: "query" as const,
  },
  {
    title: "Generate Report + Draft Email",
    prompt: "Generate a PDF report of delayed projects and draft an email to the AI Engineering department head summarizing the delays.",
    action: "query" as const,
  },
  {
    title: "View and Edit Email Drafts",
    prompt: "Open saved email drafts, version history, approvals, and mock delivery",
    action: "drafts" as const,
  },
  {
    title: "Explore Project Performance",
    prompt: "Compare active projects with the project allocation policy",
    action: "query" as const,
  },
  {
    title: "Check Delayed Projects",
    prompt: "Show all delayed projects and their deadlines",
    action: "query" as const,
  },
] as const;

export interface ChatTimelineProps {
  turns: ChatTurn[];
  inFlight: {
    active: boolean;
    activeRequestId: string | null;
  };
  onStarterSelect: (query: string) => void;
  onOpenDrafts?: () => void;
  onStopWaiting: () => void;
  onRetryQuery: (query: string) => void;
  onPrefillDraft: (query: string) => void;
}

export function ChatTimeline({
  turns,
  inFlight,
  onStarterSelect,
  onOpenDrafts,
  onStopWaiting,
  onRetryQuery,
  onPrefillDraft,
}: ChatTimelineProps) {
  return (
    <div className="chat-timeline" role="log" aria-label="Conversation transcript">
      {turns.length === 0 ? (
        <section className="chat-empty-state" aria-label="Welcome">
          <h2 className="chat-empty-title">AI Workplace Assistant</h2>
          <p className="chat-empty-copy">
            Public Demo · Synthetic Workplace Data. Ask questions about employees,
            projects, and policies, generate downloadable PDF/Excel reports, or
            draft grounded emails with human approval and simulated delivery — no login required.
          </p>
          <div className="starter-grid">
            {STARTER_QUERIES.map((item) => (
              <button
                key={item.title}
                type="button"
                className="starter-chip"
                disabled={inFlight.active}
                onClick={() => {
                  if (item.action === "drafts" && onOpenDrafts) {
                    onOpenDrafts();
                    return;
                  }
                  onStarterSelect(item.prompt);
                }}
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
