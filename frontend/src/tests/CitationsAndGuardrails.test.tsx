import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { CitationsPanel } from "../components/CitationsPanel";
import { GuardrailsPanel } from "../components/GuardrailsPanel";
import type { GuardrailSummary } from "../schemas/apiSchemas";

describe("CitationsPanel", () => {
  it("renders document corpus, synthetic demo, non-document, and malformed citation strings cleanly", () => {
    const sources = [
      "docs:Security_Policy.pdf#p4 (Access Control) [CHK-0123456789ABCDEF0123456789ABCDEF]",
      "synthetic_demo_docs:Leave_Policy.md (Annual Leave) [CHK-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA]",
      "synthetic_demo_db:projects",
      "unstructured-custom-citation [malformed-chunk]",
    ];

    render(<CitationsPanel sources={sources} status="completed" />);

    expect(screen.getByText("Sources & Citations (4)")).toBeInTheDocument();
    expect(screen.getByText("Document Corpus")).toBeInTheDocument();
    expect(screen.getByText("Doc: Security_Policy.pdf")).toBeInTheDocument();
    expect(screen.getByText("Page 4")).toBeInTheDocument();
    expect(screen.getByText("Section: Access Control")).toBeInTheDocument();
    expect(
      screen.getByText("CHK-0123456789ABCDEF0123456789ABCDEF"),
    ).toBeInTheDocument();

    expect(screen.getAllByText("Synthetic Demo")).toHaveLength(2);
    expect(screen.getByText("Verified Source")).toBeInTheDocument();
    expect(
      screen.getByText("unstructured-custom-citation [malformed-chunk]"),
    ).toBeInTheDocument();
  });

  it("omits citations completely when status is blocked", () => {
    const { container } = render(
      <CitationsPanel
        sources={[
          "docs:Secret.pdf#p1 (Internal) [CHK-0123456789ABCDEF0123456789ABCDEF]",
        ]}
        status="blocked"
      />,
    );
    expect(container).toBeEmptyDOMElement();
  });
});

describe("GuardrailsPanel", () => {
  it("displays redaction counts, stage/category details, and expandable check records", async () => {
    const user = userEvent.setup();
    const guardrails: GuardrailSummary = {
      final_action: "sanitize",
      blocked_stage: null,
      blocked_category: null,
      pii_redactions: 2,
      secret_findings: 0,
      retrieval_sanitizations: 1,
      used_grounded_fallback: false,
      checks: [
        {
          stage: "input",
          action: "sanitize",
          category: "pii_redaction",
          reason: "Masked personal email address before intent detection.",
          redactions_count: 2,
        },
        {
          stage: "retrieval_step",
          action: "sanitize",
          category: "indirect_injection",
          reason: "Neutralized embedded instruction phrase in document snippet.",
          redactions_count: 1,
        },
      ],
    };

    render(<GuardrailsPanel guardrails={guardrails} />);

    expect(screen.getByText("PII redacted: 2")).toBeInTheDocument();
    expect(screen.getByText("Retrieval sanitized: 1")).toBeInTheDocument();
    expect(
      screen.getByText("Masked personal email address before intent detection."),
    ).toBeInTheDocument();

    const toggle = screen.getByRole("button", { name: /Hide guardrail checks/i });
    await user.click(toggle);
    expect(
      screen.queryByText("Masked personal email address before intent detection."),
    ).not.toBeInTheDocument();
  });
});
