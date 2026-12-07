import { useState } from "react";
import type { GuardrailSummary } from "../schemas/apiSchemas";

export interface GuardrailsPanelProps {
  guardrails: GuardrailSummary | null;
}

function toneForAction(action: GuardrailSummary["final_action"]): string {
  switch (action) {
    case "allow":
      return "pill--success";
    case "sanitize":
    case "fallback":
      return "pill--warning";
    case "block":
      return "pill--blocked";
  }
}

export function GuardrailsPanel({ guardrails }: GuardrailsPanelProps) {
  const [expanded, setExpanded] = useState(
    () =>
      guardrails !== null &&
      (guardrails.final_action !== "allow" ||
        guardrails.pii_redactions > 0 ||
        guardrails.secret_findings > 0 ||
        guardrails.retrieval_sanitizations > 0),
  );

  if (!guardrails) {
    return null;
  }

  return (
    <section className="subpanel" aria-label="Guardrail evaluation summary">
      <div className="subpanel-header">
        <div className="citation-badges">
          <h3 className="subpanel-title">Guardrails</h3>
          <span className={`pill ${toneForAction(guardrails.final_action)}`}>
            {guardrails.final_action}
          </span>
          {guardrails.pii_redactions > 0 ? (
            <span className="pill pill--warning">
              PII redacted: {guardrails.pii_redactions}
            </span>
          ) : null}
          {guardrails.secret_findings > 0 ? (
            <span className="pill pill--danger">
              Secrets flagged: {guardrails.secret_findings}
            </span>
          ) : null}
          {guardrails.retrieval_sanitizations > 0 ? (
            <span className="pill pill--warning">
              Retrieval sanitized: {guardrails.retrieval_sanitizations}
            </span>
          ) : null}
          {guardrails.used_grounded_fallback ? (
            <span className="pill pill--neutral">Grounded fallback used</span>
          ) : null}
        </div>

        {guardrails.checks.length > 0 ? (
          <button
            type="button"
            className="btn btn--sm"
            aria-expanded={expanded}
            onClick={() => setExpanded((prev) => !prev)}
          >
            {expanded
              ? "Hide guardrail checks"
              : `Show guardrail checks (${guardrails.checks.length})`}
          </button>
        ) : null}
      </div>

      {guardrails.blocked_stage || guardrails.blocked_category ? (
        <p className="status-banner-detail">
          Blocked at stage <strong>{guardrails.blocked_stage ?? "unknown"}</strong>
          {guardrails.blocked_category ? (
            <>
              {" "}
              (category: <code>{guardrails.blocked_category}</code>)
            </>
          ) : null}
        </p>
      ) : null}

      {expanded && guardrails.checks.length > 0 ? (
        <ul className="checks-list">
          {guardrails.checks.map((check, index) => (
            <li
              key={`${check.stage}-${check.category}-${index}`}
              className="guardrail-check-card"
            >
              <div className="citation-badges">
                <span className="pill pill--mono pill--neutral">
                  {check.stage}
                </span>
                <span className={`pill ${toneForAction(check.action)}`}>
                  {check.action}
                </span>
                <span className="pill pill--mono pill--neutral">
                  {check.category}
                </span>
                {check.redactions_count > 0 ? (
                  <span className="pill pill--warning">
                    Redactions: {check.redactions_count}
                  </span>
                ) : null}
              </div>
              <p className="status-banner-detail">{check.reason}</p>
            </li>
          ))}
        </ul>
      ) : null}
    </section>
  );
}
