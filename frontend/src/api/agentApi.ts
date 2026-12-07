import {
  AgentChatRequestSchema,
  AgentChatResponseSchema,
  HealthResponseSchema,
  SkillMetadataListSchema,
  type AgentChatResponse,
  type HealthResponse,
  type SkillMetadata,
} from "../schemas/apiSchemas";
import { toPublicSkillSummary, type PublicSkillSummary } from "../types/chat";
import { validateAndNormalizeQuery } from "../utils/queryValidation";
import { ApiClientError, requestJson, type ApiRequestOptions } from "./client";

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
