import type { AgentChatResponse, IntentName, SkillMetadata } from "../schemas/apiSchemas";

/**
 * Safe user-facing projection of backend SkillMetadata.
 * Omits internal permissions, dependency graphs, operation bindings, and schema names
 * from ordinary UI surfaces.
 */
export interface PublicSkillSummary {
  name: string;
  description: string;
  enabled: boolean;
  capabilities: IntentName[];
}

export function toPublicSkillSummary(skill: SkillMetadata): PublicSkillSummary {
  return {
    name: skill.name,
    description: skill.description,
    enabled: skill.enabled,
    capabilities: [...skill.supported_intents],
  };
}

/**
 * Client-side display transcript types only.
 * Note: POST /api/v1/agent/chat accepts only { query }; each query is evaluated
 * independently on the backend without server-side conversational memory.
 */
export type ChatTurn =
  | {
      id: string;
      role: "user";
      query: string;
      createdAt: string;
      clientRequestId: string;
    }
  | {
      id: string;
      role: "assistant";
      createdAt: string;
      requestId: string;
      response: AgentChatResponse;
    }
  | {
      id: string;
      role: "assistant_error";
      createdAt: string;
      failedQuery: string;
      code: ApiErrorCode;
      httpStatus: number | null;
      message: string;
    };

export type ApiErrorCode =
  | "VALIDATION_ERROR"
  | "UNAUTHORIZED"
  | "FORBIDDEN"
  | "RATE_LIMITED"
  | "TIMEOUT"
  | "UPSTREAM_ERROR"
  | "SERVICE_UNAVAILABLE"
  | "SERVER_ERROR"
  | "CONTRACT_MISMATCH"
  | "NETWORK_ERROR"
  | "WAIT_ABORTED";
