import { useState } from "react";
import type { ChatTurn } from "../types/chat";
import { CitationsPanel } from "./CitationsPanel";
import { ClarificationCard } from "./ClarificationCard";
import { ErrorBanner } from "./ErrorBanner";
import { ExecutionTracePanel } from "./ExecutionTracePanel";
import { GuardrailsPanel } from "./GuardrailsPanel";
import { MarkdownContent } from "./MarkdownContent";
import { ReportArtifactCard } from "./ReportArtifactCard";
import { EmailDraftCard } from "./EmailDraftCard";
import { TimesheetCard } from "./TimesheetCard";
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
  const [detailsOpen, setDetailsOpen] = useState(false);
  const [copiedAnswer, setCopiedAnswer] = useState(false);

  if (turn.role === "user") {
    return (
      <article className="turn-row turn-row--user" aria-label="User message">
        <div className="bubble bubble--user">
          <p className="user-query-text">{turn.query}</p>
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
  const showAttentionBanner =
    response.status !== "completed" && response.status !== "clarification_required";

  const handleCopyAnswer = async () => {
    if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(response.answer).catch(() => undefined);
      setCopiedAnswer(true);
      window.setTimeout(() => setCopiedAnswer(false), 1800);
    }
  };

  return (
    <article
      className="turn-row turn-row--assistant"
      aria-label="Assistant response"
    >
      <div className="bubble bubble--assistant">
        {showAttentionBanner ? <StatusBanner response={response} /> : null}

        {isInputBlocked ? (
          <p className="blocked-note">
            Blocked before processing due to safety policy constraints.
          </p>
        ) : null}

        <MarkdownContent content={response.answer} />

        <ClarificationCard
          response={response}
          onPrefillDraft={onPrefillDraft}
        />

        <ReportArtifactCard artifacts={response.generated_artifacts} />
        {response.email_draft ? <EmailDraftCard initialDraft={response.email_draft} /> : null}
        {response.timesheet_result ? <TimesheetCard result={response.timesheet_result} /> : null}

        <CitationsPanel sources={response.sources} status={response.status} />

        <div className="turn-footer-actions">
          <div className="turn-footer-left">
            <button
              type="button"
              className="btn-link"
              onClick={() => void handleCopyAnswer()}
            >
              {copiedAnswer ? "Copied" : "Copy"}
            </button>

            <button
              type="button"
              className="btn-link"
              aria-expanded={detailsOpen}
              onClick={() => setDetailsOpen((prev) => !prev)}
            >
              {detailsOpen ? "Hide details" : "Details"}
            </button>

            {response.used_synthesis_fallback ? (
              <span className="turn-footnote">Deterministic summary</span>
            ) : null}
          </div>
        </div>

        {detailsOpen ? (
          <div className="details-drawer">
            <div className="details-meta-row">
              <span>
                Request ID: <code>{requestId}</code>
              </span>
              {response.selected_skills.length > 0 ? (
                <span>Skills: {response.selected_skills.join(", ")}</span>
              ) : null}
            </div>

            {!showAttentionBanner ? <StatusBanner response={response} /> : null}

            <GuardrailsPanel guardrails={response.execution_trace.guardrails} />

            <ExecutionTracePanel
              trace={response.execution_trace}
              intentResult={response.intent_result}
              usage={response.usage}
            />
          </div>
        ) : null}
      </div>
    </article>
  );
}
