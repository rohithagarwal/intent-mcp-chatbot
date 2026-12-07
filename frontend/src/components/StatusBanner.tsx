import type { AgentChatResponse, AgentResponseStatus } from "../schemas/apiSchemas";

interface StatusConfig {
  label: string;
  description: string;
}

const STATUS_META: Record<AgentResponseStatus, StatusConfig> = {
  completed: {
    label: "Completed",
    description: "Answered using grounded backend skill results.",
  },
  partial: {
    label: "Partial Result",
    description:
      "Some backend steps succeeded while one or more dependent steps failed or were skipped.",
  },
  clarification_required: {
    label: "Clarification Needed",
    description: "Additional details are required before running backend skills.",
  },
  unsupported: {
    label: "Unsupported Request",
    description: "This query falls outside supported assistant capabilities.",
  },
  unavailable: {
    label: "Capability Unavailable",
    description: "A skill needed to answer this request is currently disabled or unavailable.",
  },
  denied: {
    label: "Access Denied",
    description: "Server-side authorization policy denied permission for a required step.",
  },
  failed: {
    label: "Execution Failed",
    description: "Backend skill execution could not complete successfully.",
  },
  blocked: {
    label: "Blocked by Guardrails",
    description: "Security or grounding guardrails prevented processing or releasing content.",
  },
};

export interface StatusBannerProps {
  response: AgentChatResponse;
}

export function StatusBanner({ response }: StatusBannerProps) {
  const meta = STATUS_META[response.status];
  const guardrails = response.execution_trace.guardrails;
  const blockedDetails =
    response.status === "blocked" && guardrails?.blocked_stage
      ? `Stage: ${guardrails.blocked_stage}${
          guardrails.blocked_category ? ` • Category: ${guardrails.blocked_category}` : ""
        }`
      : null;

  return (
    <div
      className={`status-banner tone--${response.status}`}
      role="status"
      data-status={response.status}
    >
      <div className="status-banner-header">
        <p className="status-banner-title">{meta.label}</p>
        <div className="citation-badges">
          {response.used_synthesis_fallback ? (
            <span className="pill pill--neutral">Deterministic fallback</span>
          ) : null}
          <span className="pill pill--mono pill--neutral">
            {response.status}
          </span>
        </div>
      </div>
      <p className="status-banner-detail">
        {blockedDetails ? `${meta.description} (${blockedDetails})` : meta.description}
      </p>
    </div>
  );
}
