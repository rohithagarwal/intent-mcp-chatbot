import type { ChatTurn } from "../types/chat";
import { MessageBubble } from "./MessageBubble";
import { QUICK_PROMPTS } from "./QuickPromptsDrawer";

export interface ChatTimelineProps {
  turns: ChatTurn[];
  inFlight: {
    active: boolean;
    activeRequestId: string | null;
  };
  onOpenPrompts?: () => void;
  onStopWaiting: () => void;
  onRetryQuery: (query: string) => void;
  onPrefillDraft: (query: string) => void;
}

export function ChatTimeline({
  turns,
  inFlight,
  onOpenPrompts,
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
            projects, and policies, generate downloadable PDF/Excel reports, draft
            grounded emails, or manage timesheets — no login required.
          </p>
          {onOpenPrompts ? (
            <div className="empty-prompts-cta">
              <button
                type="button"
                className="btn btn--sm"
                disabled={inFlight.active}
                onClick={onOpenPrompts}
              >
                Browse Quick Prompts ({QUICK_PROMPTS.length})
              </button>
            </div>
          ) : null}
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
