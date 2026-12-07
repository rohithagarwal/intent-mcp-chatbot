import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { ExecutionTracePanel } from "../components/ExecutionTracePanel";
import { buildAgentResponseForStatus } from "./fixtures/agentResponses";

describe("ExecutionTracePanel", () => {
  it("expands partial execution trace showing step DAG dependencies, skipped status, errors, and indicative confidence", async () => {
    const user = userEvent.setup();
    const partial = buildAgentResponseForStatus("partial");

    render(
      <ExecutionTracePanel
        trace={partial.execution_trace}
        intentResult={partial.intent_result}
        usage={partial.usage}
      />,
    );

    expect(screen.getByText("partial_success")).toBeInTheDocument();
    expect(screen.getByText("3 steps")).toBeInTheDocument();

    const toggle = screen.getByRole("button", { name: /Show execution trace/i });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    await user.click(toggle);

    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("trace-001")).toBeInTheDocument();
    expect(screen.getByText("req-001")).toBeInTheDocument();
    expect(screen.getByText(/Confidence \(Indicative Only\)/i)).toBeInTheDocument();
    expect(screen.getByText("0.92")).toBeInTheDocument();
    expect(screen.getByText("225 total")).toBeInTheDocument();
    expect(screen.getByText("Depends on: step_1, step_2")).toBeInTheDocument();
    expect(screen.getByText("Document retrieval timed out.")).toBeInTheDocument();
    expect(
      screen.getByText("Skipped because upstream dependency step_2 failed."),
    ).toBeInTheDocument();
  });
});
