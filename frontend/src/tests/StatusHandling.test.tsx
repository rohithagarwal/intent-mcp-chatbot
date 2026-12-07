import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ClarificationCard } from "../components/ClarificationCard";
import { StatusBanner } from "../components/StatusBanner";
import { AGENT_RESPONSE_STATUSES } from "../schemas/apiSchemas";
import { buildAgentResponseForStatus } from "./fixtures/agentResponses";

describe("StatusBanner and ClarificationCard", () => {
  const expectedTitleByStatus = {
    completed: "Completed",
    partial: "Partial Result",
    clarification_required: "Clarification Needed",
    unsupported: "Unsupported Request",
    unavailable: "Capability Unavailable",
    denied: "Access Denied",
    failed: "Execution Failed",
    blocked: "Blocked by Guardrails",
  } as const;

  it("renders status banner cleanly for every one of the eight backend statuses", () => {
    for (const status of AGENT_RESPONSE_STATUSES) {
      const response = buildAgentResponseForStatus(status);
      const { unmount } = render(<StatusBanner response={response} />);
      expect(screen.getByText(expectedTitleByStatus[status])).toBeInTheDocument();
      expect(screen.getByText(status)).toBeInTheDocument();
      unmount();
    }
  });

  it("renders fallback badge when used_synthesis_fallback is true and blocked stage details", () => {
    const failed = buildAgentResponseForStatus("failed");
    const { rerender } = render(<StatusBanner response={failed} />);
    expect(screen.getByText(/Deterministic fallback/i)).toBeInTheDocument();

    const blocked = buildAgentResponseForStatus("blocked");
    rerender(<StatusBanner response={blocked} />);
    expect(screen.getByText(/Stage: input/i)).toBeInTheDocument();
    expect(screen.getByText(/Category: prompt_injection/i)).toBeInTheDocument();
  });

  it("renders clarification question, missing parameter groups, and prefill callback", () => {
    const clarification = buildAgentResponseForStatus("clarification_required");
    clarification.intent_result.is_low_confidence = true;
    const onPrefillDraft = vi.fn();

    render(
      <ClarificationCard
        response={clarification}
        onPrefillDraft={onPrefillDraft}
      />,
    );

    expect(screen.getByText("Clarification Prompt")).toBeInTheDocument();
    expect(screen.getByText(/Low intent confidence/i)).toBeInTheDocument();
    expect(
      screen.getByText(/Which customer name or customer ID would you like to check\?/i),
    ).toBeInTheDocument();
    expect(screen.getByText(/customer identifier:/i)).toBeInTheDocument();
    expect(screen.getByText("customer name")).toBeInTheDocument();
    expect(screen.getByText("customer id")).toBeInTheDocument();
  });
});
