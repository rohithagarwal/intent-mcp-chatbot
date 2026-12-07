import type { AgentChatResponse } from "../schemas/apiSchemas";

export interface ClarificationCardProps {
  response: AgentChatResponse;
  onPrefillDraft?: (text: string) => void;
}

function formatIdentifierLabel(raw: string): string {
  return raw.replace(/_/g, " ");
}

export function ClarificationCard({
  response,
  onPrefillDraft,
}: ClarificationCardProps) {
  if (response.status !== "clarification_required") {
    return null;
  }

  const question = response.clarification_question ?? response.answer;
  const missingGroups = response.intent_result.required_parameters_missing;

  return (
    <section
      className="clarification-card tone--clarification_required"
      aria-label="Clarification required"
    >
      <div className="status-banner-header">
        <p className="status-banner-title">Clarification Prompt</p>
        {response.intent_result.is_low_confidence ? (
          <span className="pill pill--warning">Low intent confidence</span>
        ) : null}
      </div>

      <p className="status-banner-detail">{question}</p>

      {missingGroups.length > 0 ? (
        <div className="clarification-missing-list">
          {missingGroups.map((group) => (
            <div key={group.parameter_group} className="clarification-group">
              <strong>{formatIdentifierLabel(group.parameter_group)}:</strong>
              {group.accepted_fields.map((field) => (
                <span key={field} className="capability-chip">
                  {formatIdentifierLabel(field)}
                </span>
              ))}
            </div>
          ))}
        </div>
      ) : null}

      <p className="sidebar-note">
        Please enter a complete follow-up question with the missing detail
        (each request is evaluated independently).
      </p>

      {onPrefillDraft ? (
        <div>
          <button
            type="button"
            className="btn btn--sm"
            onClick={() => onPrefillDraft(`${response.intent_result.normalized_query} `)}
          >
            Edit previous query
          </button>
        </div>
      ) : null}
    </section>
  );
}
