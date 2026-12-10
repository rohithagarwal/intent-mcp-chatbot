import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { sendChatQuery } from "../api/agentApi";
import {
  DEFAULT_COLD_START_RETRY_DELAYS_MS,
  type ChatApiClient,
} from "../state/chatContext";
import { toPublicSkillSummary } from "../types/chat";
import { buildCloudflareHeadersFile } from "../utils/securityHeaders";
import {
  SAMPLE_HEALTH_RESPONSE,
  SAMPLE_SKILLS_RESPONSE,
  buildAgentResponseForStatus,
} from "./fixtures/agentResponses";

describe("Stage 10B-1 Cloudflare Pages headers & Turnstile integration", () => {
  afterEach(() => {
    delete window.turnstile;
  });

  it("generates strict CSP headers allowing only backend origin and optional Turnstile", () => {
    const bare = buildCloudflareHeadersFile("", "");
    expect(bare).toContain("connect-src 'self';");
    expect(bare).toContain("frame-src 'none';");
    expect(bare).not.toContain("challenges.cloudflare.com");

    const prod = buildCloudflareHeadersFile(
      "https://my-bot-api.onrender.com/trailing",
      "0x4AAAAAA_PUBLIC_KEY",
    );
    expect(prod).toContain(
      "script-src 'self' https://challenges.cloudflare.com;",
    );
    expect(prod).toContain(
      "connect-src 'self' https://my-bot-api.onrender.com https://challenges.cloudflare.com;",
    );
    expect(prod).toContain("frame-src https://challenges.cloudflare.com;");
    expect(prod).toContain("X-Frame-Options: DENY");

    expect(() =>
      buildCloudflareHeadersFile("http://insecure-remote.example.com", ""),
    ).toThrow(/require https:\/\//i);
  });

  it("adds only the validated Auth0 origin to production connect-src", () => {
    const headers = buildCloudflareHeadersFile(
      "https://my-bot-api.onrender.com",
      "",
      "tenant.example.auth0.com",
    );
    expect(headers).toContain("connect-src 'self' https://my-bot-api.onrender.com https://tenant.example.auth0.com;");
    expect(() => buildCloudflareHeadersFile("", "", "https://tenant.example.auth0.com/evil")).toThrow(/HTTPS origin/);
  });

  it("attaches X-Turnstile-Token header while preserving strictly { query } payload and maps 403", async () => {
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(
      new Response(JSON.stringify(buildAgentResponseForStatus("completed")), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );

    await sendChatQuery("Show Rohit Sharma projects", {
      fetchImpl: fetchMock,
      baseUrl: "https://my-bot-api.onrender.com",
      turnstileToken: "cf-tok-123",
    });

    const [url, init] = fetchMock.mock.calls[0]!;
    expect(url).toBe("https://my-bot-api.onrender.com/api/v1/agent/chat");
    expect((init?.headers as Record<string, string>)["X-Turnstile-Token"]).toBe(
      "cf-tok-123",
    );
    expect(JSON.parse(String(init?.body))).toEqual({
      query: "Show Rohit Sharma projects",
    });

    const forbiddenFetch = vi.fn<typeof fetch>().mockResolvedValue(
      new Response(JSON.stringify({ detail: "Challenge required" }), {
        status: 403,
        headers: { "Content-Type": "application/json" },
      }),
    );
    await expect(
      sendChatQuery("Show Rohit Sharma projects", { fetchImpl: forbiddenFetch }),
    ).rejects.toMatchObject({ code: "FORBIDDEN", httpStatus: 403 });
  });

  it("configures a bounded ~90s default cold-start retry window and recovers mid-sequence", async () => {
    const totalMs = DEFAULT_COLD_START_RETRY_DELAYS_MS.reduce((a, b) => a + b, 0);
    expect(totalMs).toBe(90_000);

    const fetchHealth = vi
      .fn<ChatApiClient["fetchHealth"]>()
      .mockRejectedValueOnce(new Error("Service waking up"))
      .mockResolvedValueOnce({
        data: SAMPLE_HEALTH_RESPONSE,
        requestId: "req-wake-2",
      });

    const client: ChatApiClient = {
      fetchHealth,
      fetchPublicSkillSummaries: vi.fn().mockResolvedValue({
        data: SAMPLE_SKILLS_RESPONSE.map(toPublicSkillSummary),
        requestId: "req-skills",
      }),
      sendChatQuery: vi.fn().mockResolvedValue({
        data: buildAgentResponseForStatus("completed"),
        requestId: "req-chat",
      }),
    };

    render(<App apiClient={client} coldStartRetryDelaysMs={[20, 40]} />);

    expect(
      await screen.findByText(/Backend waking from cold start \(retry 1\/2/i),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /Retry connection/i }),
    ).toBeEnabled();

    expect(
      await screen.findByText(/Backend Healthy \(v0\.1\.0\)/i),
    ).toBeInTheDocument();
    expect(fetchHealth).toHaveBeenCalledTimes(2);
  });

  it("stops after bounded cold-start retries without infinite loops and allows manual retry", async () => {
    const user = userEvent.setup();
    const fetchHealth = vi
      .fn<ChatApiClient["fetchHealth"]>()
      .mockRejectedValueOnce(new Error("Booting 1"))
      .mockRejectedValueOnce(new Error("Booting 2"))
      .mockRejectedValueOnce(new Error("Booting 3"))
      .mockResolvedValueOnce({
        data: SAMPLE_HEALTH_RESPONSE,
        requestId: "req-manual-recover",
      });

    const client: ChatApiClient = {
      fetchHealth,
      fetchPublicSkillSummaries: vi.fn().mockResolvedValue({
        data: SAMPLE_SKILLS_RESPONSE.map(toPublicSkillSummary),
        requestId: "req-skills",
      }),
      sendChatQuery: vi.fn(),
    };

    render(<App apiClient={client} coldStartRetryDelaysMs={[10, 10]} />);

    expect(
      await screen.findByText(/Backend did not respond after ~90s of cold-start retries/i),
    ).toBeInTheDocument();
    // 1 initial attempt + 2 retries = 3 calls total (no infinite retries)
    expect(fetchHealth).toHaveBeenCalledTimes(3);

    await user.click(screen.getByRole("button", { name: /Retry connection/i }));
    expect(
      await screen.findByText(/Backend Healthy \(v0\.1\.0\)/i),
    ).toBeInTheDocument();
    expect(fetchHealth).toHaveBeenCalledTimes(4);
  });

  it("prevents duplicate chat submissions while a request is already in flight", async () => {
    const user = userEvent.setup();
    let resolveChat!: (value: { data: ReturnType<typeof buildAgentResponseForStatus>; requestId: string }) => void;
    const sendMock = vi.fn<ChatApiClient["sendChatQuery"]>().mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveChat = resolve;
        }),
    );

    const client: ChatApiClient = {
      fetchHealth: vi.fn().mockResolvedValue({
        data: SAMPLE_HEALTH_RESPONSE,
        requestId: "req-h",
      }),
      fetchPublicSkillSummaries: vi.fn().mockResolvedValue({
        data: SAMPLE_SKILLS_RESPONSE.map(toPublicSkillSummary),
        requestId: "req-s",
      }),
      sendChatQuery: sendMock,
    };

    render(<App apiClient={client} />);
    await screen.findByText(/Backend Healthy/i);

    const textarea = screen.getByLabelText(/Enter a self-contained question/i);
    await user.type(textarea, "Show Rohit Sharma projects");
    const sendButton = screen.getByRole("button", { name: /^Send$/i });
    await user.dblClick(sendButton);

    expect(sendMock).toHaveBeenCalledTimes(1);

    resolveChat({
      data: buildAgentResponseForStatus("completed"),
      requestId: "req-done",
    });
    expect(
      await screen.findByText(/Leave policy allows 20 paid vacation days/i),
    ).toBeInTheDocument();
  });

  it("requires and resets single-use Turnstile token when site key is configured", async () => {
    const user = userEvent.setup();
    let capturedCallback: ((token: string) => void) | undefined;
    const resetSpy = vi.fn();

    window.turnstile = {
      render: (_el, options) => {
        capturedCallback = options.callback;
        return "wid-1";
      },
      reset: resetSpy,
      remove: vi.fn(),
    };

    const sendMock = vi.fn<ChatApiClient["sendChatQuery"]>().mockResolvedValue({
      data: buildAgentResponseForStatus("completed"),
      requestId: "req-ts-1",
    });

    const client: ChatApiClient = {
      fetchHealth: vi.fn().mockResolvedValue({
        data: SAMPLE_HEALTH_RESPONSE,
        requestId: "req-h",
      }),
      fetchPublicSkillSummaries: vi.fn().mockResolvedValue({
        data: SAMPLE_SKILLS_RESPONSE.map(toPublicSkillSummary),
        requestId: "req-s",
      }),
      sendChatQuery: sendMock,
    };

    render(
      <App
        apiClient={client}
        turnstileSiteKey="1x00000000000000000000AA"
      />,
    );

    await screen.findByText(/Backend Healthy/i);
    await waitFor(() => expect(capturedCallback).toBeDefined());

    const textarea = screen.getByLabelText(/Enter a self-contained question/i);
    await user.type(textarea, "What is the leave policy?");

    await user.click(screen.getByRole("button", { name: /^Send$/i }));
    expect(
      await screen.findByText(/Please complete the human verification challenge/i),
    ).toBeInTheDocument();
    expect(sendMock).not.toHaveBeenCalled();

    capturedCallback?.("cf-single-use-tok");
    await user.click(screen.getByRole("button", { name: /^Send$/i }));

    await waitFor(() => expect(sendMock).toHaveBeenCalledTimes(1));
    expect(sendMock).toHaveBeenCalledWith(
      "What is the leave policy?",
      expect.objectContaining({ turnstileToken: "cf-single-use-tok" }),
    );
    await waitFor(() => expect(resetSpy).toHaveBeenCalledWith("wid-1"));
  });
});
