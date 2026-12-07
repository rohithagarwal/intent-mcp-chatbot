import { describe, expect, it, vi } from "vitest";
import {
  fetchHealth,
  fetchPublicSkillSummaries,
  fetchSkills,
  sendChatQuery,
} from "../api/agentApi";
import { ApiClientError } from "../api/client";
import {
  SAMPLE_HEALTH_RESPONSE,
  SAMPLE_SKILLS_RESPONSE,
  buildAgentResponseForStatus,
} from "./fixtures/agentResponses";

function mockJsonResponse(body: unknown, status = 200, requestId = "srv-req-1"): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "Content-Type": "application/json",
      "X-Request-ID": requestId,
    },
  });
}

describe("agentApi client", () => {
  it("fetches and validates /health", async () => {
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(
      mockJsonResponse(SAMPLE_HEALTH_RESPONSE),
    );
    const result = await fetchHealth({ fetchImpl: fetchMock, baseUrl: "" });
    expect(result.data.app_name).toBe(SAMPLE_HEALTH_RESPONSE.app_name);
    expect(fetchMock).toHaveBeenCalledWith(
      "/health",
      expect.objectContaining({ method: "GET" }),
    );
  });

  it("fetches /api/v1/agent/skills and projects safe public skill summaries", async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockImplementation(() => Promise.resolve(mockJsonResponse(SAMPLE_SKILLS_RESPONSE)));

    const raw = await fetchSkills({ fetchImpl: fetchMock, baseUrl: "http://127.0.0.1:8000/" });
    expect(raw.data).toHaveLength(2);
    expect(fetchMock).toHaveBeenCalledWith(
      "http://127.0.0.1:8000/api/v1/agent/skills",
      expect.objectContaining({ method: "GET" }),
    );

    const summaries = await fetchPublicSkillSummaries({ fetchImpl: fetchMock, baseUrl: "" });
    expect(summaries.data[0]?.capabilities).toContain("get_projects");
  });

  it("sends strictly { query } payload and validates AgentChatResponse", async () => {
    const expected = buildAgentResponseForStatus("completed");
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(mockJsonResponse(expected));

    const result = await sendChatQuery("  What is the   annual leave policy? ", {
      fetchImpl: fetchMock,
      baseUrl: "",
    });

    expect(result.data.status).toBe("completed");
    expect(result.requestId).toBe(expected.execution_trace.request_id);

    const [, init] = fetchMock.mock.calls[0]!;
    expect(init?.method).toBe("POST");
    const parsedBody = JSON.parse(String(init?.body)) as Record<string, unknown>;
    expect(Object.keys(parsedBody)).toEqual(["query"]);
    expect(parsedBody.query).toBe("What is the annual leave policy?");
  });

  it("fails validation locally on blank queries without calling fetch", async () => {
    const fetchMock = vi.fn<typeof fetch>();
    await expect(sendChatQuery("   ", { fetchImpl: fetchMock })).rejects.toMatchObject({
      code: "VALIDATION_ERROR",
    });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("maps browser AbortError to WAIT_ABORTED without claiming backend cancellation", async () => {
    const abortErr = new DOMException("The user aborted a request.", "AbortError");
    const fetchMock = vi.fn<typeof fetch>().mockRejectedValue(abortErr);

    await expect(
      sendChatQuery("Show active projects", { fetchImpl: fetchMock }),
    ).rejects.toThrow(/Stopped waiting for the response in the browser/i);

    try {
      await sendChatQuery("Show active projects", { fetchImpl: fetchMock });
    } catch (err) {
      expect(err).toBeInstanceOf(ApiClientError);
      expect((err as ApiClientError).code).toBe("WAIT_ABORTED");
    }
  });

  it("maps HTTP 422, 429, 502, 503, 504 errors cleanly", async () => {
    const cases: Array<[number, string]> = [
      [422, "VALIDATION_ERROR"],
      [429, "RATE_LIMITED"],
      [502, "UPSTREAM_ERROR"],
      [503, "SERVICE_UNAVAILABLE"],
      [504, "TIMEOUT"],
    ];

    for (const [status, expectedCode] of cases) {
      const fetchMock = vi
        .fn<typeof fetch>()
        .mockResolvedValue(mockJsonResponse({ detail: `HTTP ${status} error` }, status));

      await expect(
        sendChatQuery("Show active projects", { fetchImpl: fetchMock }),
      ).rejects.toMatchObject({
        code: expectedCode,
        httpStatus: status,
        message: `HTTP ${status} error`,
      });
    }
  });

  it("fails closed with CONTRACT_MISMATCH when backend returns malformed payload", async () => {
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(
      mockJsonResponse({ status: "completed", unexpected: true }),
    );
    await expect(
      sendChatQuery("Show active projects", { fetchImpl: fetchMock }),
    ).rejects.toMatchObject({
      code: "CONTRACT_MISMATCH",
    });
  });
});
