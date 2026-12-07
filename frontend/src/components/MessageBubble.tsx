import type { ChatTurn } from "../types/chat";
import { CitationsPanel } from "./CitationsPanel";
import { ClarificationCard } from "./ClarificationCard";
import { ErrorBanner } from "./ErrorBanner";
import { ExecutionTracePanel } from "./ExecutionTracePanel";
import { GuardrailsPanel } from "./GuardrailsPanel";
import { StatusBanner } from "./StatusBanner";

export interface MessageBubbleProps {
  turn: ChatTurn;
  isRequestInFlight: boolean;
  onRetryQuery: (query: string) => void;
  onPrefillDraft: (query: string) => void;
}

export function MessageBubble({
  turn,
  isRequestInFlight,
  onRetryQuery,
  onPrefillDraft,
}: MessageBubbleProps) {
  if (turn.role === "user") {
    return (
      <article className="turn-row turn-row--user" aria-label="User message">
        <div className="turn-meta">
          <span>You</span>
          <span className="pill pill--mono pill--neutral">
            {turn.clientRequestId}
          </span>
        </div>
        <div className="bubble bubble--user">
          <p className="answer-text">{turn.query}</p>
        </div>
      </article>
    );
  }

  if (turn.role === "assistant_error") {
    return (
      <article
        className="turn-row turn-row--assistant"
        aria-label="Assistant error"
      >
        <div className="turn-meta">
          <span>Assistant</span>
        </div>
        <div className="bubble bubble--assistant">
          <ErrorBanner
            turn={turn}
            isRequestInFlight={isRequestInFlight}
            onRetryQuery={onRetryQuery}
          />
        </div>
      </article>
    );
  }

  const { response, requestId } = turn;
  const isInputBlocked =
    response.status === "blocked" &&
    response.intent_result.normalized_query === "[BLOCKED_BY_GUARDRAILS]";

  return (
    <article
      className="turn-row turn-row--assistant"
      aria-label="Assistant response"
    >
      <div className="turn-meta">
        <span>Assistant</span>
        <span className="pill pill--mono pill--neutral">{requestId}</span>
        {response.selected_skills.length > 0 ? (
          <span>Skills: {response.selected_skills.join(", ")}</span>
        ) : null}
      </div>

      <div className="bubble bubble--assistant">
        <StatusBanner response={response} />

        {isInputBlocked ? (
          <p className="sidebar-note">
            Input screened before intent classification (
            <code>[BLOCKED_BY_GUARDRAILS]</code>).
          </p>
        ) : null}

        <p className="answer-text">{response.answer}</p>

        <ClarificationCard
          response={response}
          onPrefillDraft={onPrefillDraft}
        />

        <CitationsPanel sources={response.sources} status={response.status} />

        <GuardrailsPanel guardrails={response.execution_trace.guardrails} />

        <ExecutionTracePanel
          trace={response.execution_trace}
          intentResult={response.intent_result}
          usage={response.usage}
        />
      </div>
    </article>
  );
}
