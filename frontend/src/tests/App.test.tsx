import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { ApiClientError, type ApiRequestOptions } from "../api/client";
import type { ChatApiClient } from "../state/chatContext";
import { toPublicSkillSummary } from "../types/chat";
import {
  SAMPLE_HEALTH_RESPONSE,
  SAMPLE_SKILLS_RESPONSE,
  buildAgentResponseForStatus,
} from "./fixtures/agentResponses";

function buildMockClient(overrides: Partial<ChatApiClient> = {}): ChatApiClient {
  return {
    fetchHealth: vi.fn().mockResolvedValue({
      data: SAMPLE_HEALTH_RESPONSE,
      requestId: "req-health",
    }),
    fetchPublicSkillSummaries: vi.fn().mockResolvedValue({
      data: SAMPLE_SKILLS_RESPONSE.map(toPublicSkillSummary),
      requestId: "req-skills",
    }),
    sendChatQuery: vi.fn().mockResolvedValue({
      data: buildAgentResponseForStatus("completed"),
      requestId: "req-chat-1",
    }),
    ...overrides,
  };
}

describe("App interactive flows", () => {
  it("loads health status and public skills, submits a query, renders answer, and clears transcript", async () => {
    const user = userEvent.setup();
    const client = buildMockClient();
    render(<App apiClient={client} />);

    expect(
      await screen.findByText(/Backend Healthy \(v0\.1\.0\)/i),
    ).toBeInTheDocument();

    // Capabilities drawer starts collapsed for a clean chat workspace, opens on click
    expect(screen.queryByText("database")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /Capabilities \(2\)/i }));
    expect(screen.getByText("database")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /Close capabilities drawer/i }));
    expect(screen.queryByText("database")).not.toBeInTheDocument();

    const textarea = screen.getByLabelText(/Enter a self-contained question/i);
    await user.type(textarea, "What is the leave policy?");
    expect(screen.getByText("25 / 4000 characters")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /^Send$/i }));

    expect(
      await screen.findByText(/Leave policy allows 20 paid vacation days/i),
    ).toBeInTheDocument();
    expect(client.sendChatQuery).toHaveBeenCalledWith(
      "What is the leave policy?",
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );

    // Internal Guardrails & Execution Trace stay tucked behind Details until requested
    expect(screen.queryByText(/Show guardrail checks/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/Show execution trace/i)).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /^Details$/i }));
    expect(screen.getByText(/Show execution trace/i)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /Hide details/i }));

    await user.click(screen.getByRole("button", { name: /Clear transcript/i }));
    expect(screen.getByText(/AI Workplace Assistant/i)).toBeInTheDocument();
  });

  it("supports browser-side wait cancellation with Stop waiting without claiming backend cancellation", async () => {
    const user = userEvent.setup();
    const slowSend = vi.fn(
      (_rawQuery: string, options?: ApiRequestOptions) =>
        new Promise<never>((_resolve, reject) => {
          options?.signal?.addEventListener("abort", () => {
            reject(
              new ApiClientError(
                "Stopped waiting for the response in the browser. Backend processing may still complete.",
                { code: "WAIT_ABORTED", requestId: options?.requestId ?? null },
              ),
            );
          });
        }),
    );

    const client = buildMockClient({ sendChatQuery: slowSend });
    render(<App apiClient={client} />);
    await screen.findByText(/Backend Healthy/i);

    const textarea = screen.getByLabelText(/Enter a self-contained question/i);
    await user.type(textarea, "Show all active projects");
    await user.click(screen.getByRole("button", { name: /^Send$/i }));

    const stopButtons = await screen.findAllByRole("button", {
      name: /Stop waiting/i,
    });
    expect(stopButtons.length).toBeGreaterThanOrEqual(1);
    await user.click(stopButtons[0]!);

    expect(await screen.findByText(/Stopped Waiting in Browser/i)).toBeInTheDocument();
    expect(
      screen.getByText(/Backend processing may still complete/i),
    ).toBeInTheDocument();
  });

  it("validates blank queries locally and supports clarification follow-up prefill and HTTP error retry", async () => {
    const user = userEvent.setup();
    const sendMock = vi
      .fn<ChatApiClient["sendChatQuery"]>()
      .mockRejectedValueOnce(
        new ApiClientError("LLM provider rate limit exceeded.", {
          code: "RATE_LIMITED",
          httpStatus: 429,
        }),
      )
      .mockResolvedValueOnce({
        data: buildAgentResponseForStatus("clarification_required"),
        requestId: "req-clarify",
      });

    const client = buildMockClient({
      fetchHealth: vi.fn().mockRejectedValue(new Error("Connection refused")),
      sendChatQuery: sendMock,
    });

    render(<App apiClient={client} />);
    expect(await screen.findByText("Backend Unreachable")).toBeInTheDocument();

    // Blank submission caught locally
    await user.click(screen.getByRole("button", { name: /^Send$/i }));
    expect(
      screen.getByText(/Please enter a non-empty question or message\./i),
    ).toBeInTheDocument();
    expect(sendMock).not.toHaveBeenCalled();

    // Submit valid query -> hits 429 error banner -> click Retry -> gets clarification_required
    const textarea = screen.getByLabelText(/Enter a self-contained question/i);
    await user.type(textarea, "Show customer activity");
    await user.click(screen.getByRole("button", { name: /^Send$/i }));

    expect(await screen.findByText(/Rate Limit Exceeded \(HTTP 429\)/i)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /Retry query/i }));

    expect(await screen.findByText("Clarification Prompt")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /Edit previous query/i }));
    await waitFor(() => {
      expect(textarea).toHaveValue("What is the annual leave policy? ");
    });
  });

  it("keeps initial composer clean, shows validation only on invalid submit, and clears upon valid input", async () => {
    const user = userEvent.setup();
    const client = buildMockClient();
    render(<App apiClient={client} />);
    await screen.findByText(/Backend Healthy/i);

    // 1. Initial load: zero validation alerts displayed
    expect(
      screen.queryByText(/Please enter a non-empty question or message\./i),
    ).not.toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();

    // 2. Submitting blank input reveals validation feedback
    await user.click(screen.getByRole("button", { name: /^Send$/i }));
    expect(
      screen.getByText(/Please enter a non-empty question or message\./i),
    ).toBeInTheDocument();

    // 3. Typing whitespace alone keeps validation visible; entering valid query clears it
    const textarea = screen.getByLabelText(/Enter a self-contained question/i);
    await user.type(textarea, "   ");
    expect(
      screen.getByText(/Please enter a non-empty question or message\./i),
    ).toBeInTheDocument();

    await user.type(textarea, "Show active projects");
    expect(
      screen.queryByText(/Please enter a non-empty question or message\./i),
    ).not.toBeInTheDocument();

    // 4. Over-limit input shows max-length feedback on submit and clears when shortened
    fireEvent.change(textarea, { target: { value: "a".repeat(4001) } });
    await user.click(screen.getByRole("button", { name: /^Send$/i }));
    expect(
      screen.getByText(/Query exceeds the maximum length of 4000 characters\./i),
    ).toBeInTheDocument();

    fireEvent.change(textarea, { target: { value: "Show active projects" } });
    expect(
      screen.queryByText(/Query exceeds the maximum length of 4000 characters\./i),
    ).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /^Send$/i }));
    expect(client.sendChatQuery).toHaveBeenCalledWith(
      "Show active projects",
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
  });

  it("merges short clarification follow-up answers with the pending original request", async () => {
    const user = userEvent.setup();
    const client = buildMockClient({
      sendChatQuery: vi
        .fn()
        .mockResolvedValueOnce({
          data: {
            ...buildAgentResponseForStatus("clarification_required"),
            answer: "Which recipient should I use?",
            clarification_question: "Which recipient should I use?",
          },
          requestId: "req-c1",
        })
        .mockResolvedValueOnce({
          data: {
            ...buildAgentResponseForStatus("completed"),
            answer: "Draft created for rohith@gmail.com.",
          },
          requestId: "req-c2",
        }),
    });

    render(<App apiClient={client} coldStartRetryDelaysMs={[0]} />);
    const textarea = await screen.findByLabelText(/Enter a self-contained question/i);
    await user.type(textarea, "Draft an email to the department head");
    await user.click(screen.getByRole("button", { name: /^Send$/i }));

    expect((await screen.findAllByText(/Which recipient should I use\?/i)).length).toBeGreaterThan(0);

    await user.type(textarea, "rohith@gmail.com");
    await user.click(screen.getByRole("button", { name: /^Send$/i }));

    await waitFor(() =>
      expect(client.sendChatQuery).toHaveBeenNthCalledWith(
        2,
        "Draft an email to the department head (rohith@gmail.com)",
        expect.objectContaining({ signal: expect.any(AbortSignal) }),
      ),
    );
    expect(await screen.findByText(/Draft created for rohith@gmail\.com\./i)).toBeInTheDocument();
  });
});
