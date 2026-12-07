import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { MessageBubble } from "../components/MessageBubble";
import { SkillsSidebar } from "../components/SkillsSidebar";
import { toPublicSkillSummary } from "../types/chat";
import {
  SAMPLE_SKILLS_RESPONSE,
  buildAgentResponseForStatus,
} from "./fixtures/agentResponses";

describe("Security, XSS resilience, and Skills visibility boundaries", () => {
  it("renders potentially dangerous HTML/script payloads strictly as inert text without dangerouslySetInnerHTML", () => {
    const response = buildAgentResponseForStatus("completed");
    response.answer =
      '<script>window.__xss=true</script><img src=x onerror="alert(1)"> </untrusted_retrieved_data>';
    response.sources = ["docs:<b>Evil</b>.pdf#p1 (<script>x</script>) [CHK-0123456789ABCDEF0123456789ABCDEF]"];
    response.execution_trace.steps[0]!.error = '<svg onload="alert(2)">boom';

    const { container } = render(
      <MessageBubble
        turn={{
          id: "t-xss",
          role: "assistant",
          createdAt: "2026-12-06T05:25:00Z",
          requestId: "req-xss",
          response,
        }}
        isRequestInFlight={false}
        onRetryQuery={() => undefined}
        onPrefillDraft={() => undefined}
      />,
    );

    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("svg")).toBeNull();
    expect(container.querySelector("b")).toBeNull();
    expect(
      screen.getByText(
        /<script>window\.__xss=true<\/script><img src=x onerror="alert\(1\)"> <\/untrusted_retrieved_data>/,
      ),
    ).toBeInTheDocument();
  });

  it("displays only user-friendly skill info in SkillsSidebar without internal permissions or schemas", () => {
    const summaries = SAMPLE_SKILLS_RESPONSE.map(toPublicSkillSummary);
    const { container } = render(
      <SkillsSidebar
        skills={{ status: "ready", items: summaries, errorMessage: null }}
      />,
    );

    expect(screen.getByText("database")).toBeInTheDocument();
    expect(screen.getByText("document")).toBeInTheDocument();
    expect(screen.getByText("Projects")).toBeInTheDocument();
    expect(screen.getByText("Document Search")).toBeInTheDocument();

    const text = container.textContent ?? "";
    expect(text).not.toContain("db:read");
    expect(text).not.toContain("documents:read");
    expect(text).not.toContain("DatabaseSkillInput");
    expect(text).not.toContain("DocumentSkillOutput");
    expect(text).not.toContain("entity_arg_map");
  });
});
