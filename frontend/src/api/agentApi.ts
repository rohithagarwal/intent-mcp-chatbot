import {
  AgentChatRequestSchema,
  AgentChatResponseSchema,
  HealthResponseSchema,
  SkillMetadataListSchema,
  type AgentChatResponse,
  type HealthResponse,
  type ReportArtifactMetadata,
  type SkillMetadata,
} from "../schemas/apiSchemas";
import { toPublicSkillSummary, type PublicSkillSummary } from "../types/chat";
import { validateAndNormalizeQuery } from "../utils/queryValidation";
import { createSafeRequestId } from "../utils/requestId";
import { ApiClientError, requestJson, resolveApiBaseUrl, type ApiRequestOptions } from "./client";

export async function fetchHealth(
  options: ApiRequestOptions = {},
): Promise<{ data: HealthResponse; requestId: string }> {
  return requestJson("/health", HealthResponseSchema, {
    ...options,
    method: "GET",
  });
}

export async function fetchSkills(
  options: ApiRequestOptions = {},
): Promise<{ data: SkillMetadata[]; requestId: string }> {
  return requestJson("/api/v1/agent/skills", SkillMetadataListSchema, {
    ...options,
    method: "GET",
  });
}

export async function fetchPublicSkillSummaries(
  options: ApiRequestOptions = {},
): Promise<{ data: PublicSkillSummary[]; requestId: string }> {
  const { data, requestId } = await fetchSkills(options);
  return {
    data: data.map(toPublicSkillSummary),
    requestId,
  };
}

/**
 * Submit a single self-contained user query to POST /api/v1/agent/chat.
 * Strictly sends `{ query }` only: permissions, roles, and conversation history
 * are never sent from the browser.
 */
export async function sendChatQuery(
  rawQuery: string,
  options: ApiRequestOptions = {},
): Promise<{ data: AgentChatResponse; requestId: string }> {
  const check = validateAndNormalizeQuery(rawQuery);
  if (!check.ok) {
    throw new ApiClientError(check.error, {
      code: "VALIDATION_ERROR",
      requestId: options.requestId ?? null,
    });
  }

  // Re-validate strictly with AgentChatRequestSchema so extra fields can never exist.
  const payload = AgentChatRequestSchema.parse({ query: check.normalizedQuery });

  const { data, requestId } = await requestJson(
    "/api/v1/agent/chat",
    AgentChatResponseSchema,
    {
      ...options,
      method: "POST",
      body: { query: payload.query },
    },
  );

  return {
    data,
    requestId: data.execution_trace.request_id || requestId,
  };
}

const SAFE_DOWNLOAD_PATH_RE = /^\/api\/v1\/reports\/rep_[A-Za-z0-9_-]{20,48}\/download$/;

export async function downloadReportArtifact(
  artifact: ReportArtifactMetadata,
  options: ApiRequestOptions = {},
): Promise<{ blob: Blob; filename: string; requestId: string }> {
  if (!SAFE_DOWNLOAD_PATH_RE.test(artifact.download_url)) {
    throw new ApiClientError("Invalid report download path.", {
      code: "VALIDATION_ERROR",
      requestId: options.requestId ?? null,
    });
  }

  const fetchFn = options.fetchImpl ?? fetch;
  const baseUrl = resolveApiBaseUrl(options.baseUrl);
  const url = `${baseUrl}${artifact.download_url}`;
  const reqId = options.requestId ?? createSafeRequestId();

  let response: Response;
  try {
    response = await fetchFn(url, {
      method: "GET",
      headers: {
        "X-Request-ID": reqId,
      },
      signal: options.signal,
    });
  } catch (err) {
    throw new ApiClientError("Unable to download report artifact.", {
      code: "NETWORK_ERROR",
      requestId: reqId,
    });
  }

  if (!response.ok) {
    throw new ApiClientError(`Report download failed (HTTP ${response.status}).`, {
      code: response.status === 403 ? "FORBIDDEN" : "SERVER_ERROR",
      httpStatus: response.status,
      requestId: reqId,
    });
  }

  const blob = await response.blob();
  return {
    blob,
    filename: artifact.filename,
    requestId: response.headers.get("X-Request-ID") ?? reqId,
  };
}
