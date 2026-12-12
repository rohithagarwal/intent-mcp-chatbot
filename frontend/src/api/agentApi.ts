import { z } from "zod";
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
import {
  ApiClientError,
  requestAuthorizedBlob,
  requestJson,
  type ApiRequestOptions,
} from "./client";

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
const SAFE_ARTIFACT_ID_RE = /^rep_[A-Za-z0-9_-]{20,48}$/;

function extractFilenameFromDisposition(
  header: string | null,
  fallback: string,
): string {
  if (!header) return fallback;
  const match = /filename="([^"\\/\r\n]+)"/i.exec(header);
  return match?.[1] ? match[1] : fallback;
}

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

  const { blob, contentDisposition, requestId } = await requestAuthorizedBlob(
    artifact.download_url,
    options,
  );
  return {
    blob,
    filename: extractFilenameFromDisposition(contentDisposition, artifact.filename),
    requestId,
  };
}

export async function downloadArtifactById(
  artifactId: string,
  options: ApiRequestOptions = {},
): Promise<{ blob: Blob; filename: string; requestId: string }> {
  const cleaned = artifactId.trim();
  if (!SAFE_ARTIFACT_ID_RE.test(cleaned)) {
    throw new ApiClientError("Invalid report artifact identifier.", {
      code: "VALIDATION_ERROR",
      requestId: options.requestId ?? null,
    });
  }

  const { blob, contentDisposition, requestId } = await requestAuthorizedBlob(
    `/api/v1/reports/${encodeURIComponent(cleaned)}/download`,
    options,
  );
  return {
    blob,
    filename: extractFilenameFromDisposition(contentDisposition, cleaned),
    requestId,
  };
}

export async function resetConversationContext(
  options: ApiRequestOptions = {},
): Promise<void> {
  await requestJson(
    "/api/v1/agent/context/reset",
    z.object({ cleared: z.boolean() }),
    {
      ...options,
      method: "POST",
      body: {},
    },
  );
}
