import { useState } from "react";
import type {
  ExecutionTrace,
  IntentDetectionResult,
  LLMUsage,
  SkillExecutionRecord,
} from "../schemas/apiSchemas";

export interface ExecutionTracePanelProps {
  trace: ExecutionTrace;
  intentResult: IntentDetectionResult;
  usage: LLMUsage | null;
}

function stepToneClass(status: SkillExecutionRecord["status"]): string {
  switch (status) {
    case "success":
      return "pill--success";
    case "skipped":
      return "pill--warning";
    case "failed":
    case "denied":
      return "pill--danger";
    case "blocked":
      return "pill--blocked";
  }
}

export function ExecutionTracePanel({
  trace,
  intentResult,
  usage,
}: ExecutionTracePanelProps) {
  const [expanded, setExpanded] = useState(false);

  return (
    <section className="subpanel" aria-label="Execution trace">
      <div className="subpanel-header">
        <div className="citation-badges">
          <h3 className="subpanel-title">Execution Trace</h3>
          <span className="pill pill--mono pill--neutral">
            {trace.overall_status}
          </span>
          <span className="pill pill--mono pill--neutral">
            {trace.total_latency_ms.toFixed(1)} ms
          </span>
          <span className="pill pill--mono pill--neutral">
            {trace.steps.length} step{trace.steps.length === 1 ? "" : "s"}
          </span>
        </div>

        <button
          type="button"
          className="btn btn--sm"
          aria-expanded={expanded}
          onClick={() => setExpanded((prev) => !prev)}
        >
          {expanded ? "Hide execution trace" : "Show execution trace"}
        </button>
      </div>

      {expanded ? (
        <>
          <div className="trace-summary-grid">
            <div className="trace-stat">
              <span className="trace-stat-label">Trace ID</span>
              <span className="trace-stat-value">{trace.trace_id}</span>
            </div>
            <div className="trace-stat">
              <span className="trace-stat-label">Request ID</span>
              <span className="trace-stat-value">{trace.request_id}</span>
            </div>
            <div className="trace-stat">
              <span className="trace-stat-label">Detected Intent</span>
              <span className="trace-stat-value">{trace.intent}</span>
            </div>
            <div className="trace-stat">
              <span className="trace-stat-label">
                Confidence (Indicative Only)
              </span>
              <span className="trace-stat-value">
                {intentResult.confidence.toFixed(2)}
              </span>
            </div>
            <div className="trace-stat">
              <span className="trace-stat-label">Planner Action</span>
              <span className="trace-stat-value">{trace.action}</span>
            </div>
            <div className="trace-stat">
              <span className="trace-stat-label">Token Usage</span>
              <span className="trace-stat-value">
                {usage?.total_tokens !== null && usage?.total_tokens !== undefined
                  ? `${usage.total_tokens} total`
                  : "N/A"}
              </span>
            </div>
          </div>

          {trace.steps.length === 0 ? (
            <p className="sidebar-note">No skill steps executed for this turn.</p>
          ) : (
            <ul className="trace-steps-list">
              {trace.steps.map((step) => (
                <li key={step.step_id} className="trace-step-card">
                  <div className="trace-step-top">
                    <div className="citation-badges">
                      <span className="pill pill--mono pill--neutral">
                        {step.step_id}
                      </span>
                      <strong>{step.skill_name}</strong>
                      <code className="citation-raw">{step.operation}</code>
                    </div>

                    <div className="citation-badges">
                      <span className={`pill ${stepToneClass(step.status)}`}>
                        {step.status}
                      </span>
                      <span className="pill pill--mono pill--neutral">
                        {step.latency_ms.toFixed(1)} ms
                      </span>
                    </div>
                  </div>

                  {step.depends_on.length > 0 ? (
                    <p className="sidebar-note">
                      Depends on: {step.depends_on.join(", ")}
                    </p>
                  ) : null}

                  {step.sources.length > 0 ? (
                    <p className="sidebar-note">
                      Step sources: {step.sources.join(" | ")}
                    </p>
                  ) : null}

                  {step.error ? (
                    <p className="trace-step-error">{step.error}</p>
                  ) : null}
                </li>
              ))}
            </ul>
          )}
        </>
      ) : null}
    </section>
  );
}
