import { describe, expect, it } from "vitest";
import {
  AGENT_RESPONSE_STATUSES,
  AgentChatRequestSchema,
  AgentChatResponseSchema,
  HealthResponseSchema,
  LLMUsageSchema,
  SkillMetadataListSchema,
  SkillMetadataSchema,
} from "../schemas/apiSchemas";
import { toPublicSkillSummary } from "../types/chat";
import {
  SAMPLE_HEALTH_RESPONSE,
  SAMPLE_SKILLS_RESPONSE,
  buildAgentResponseForStatus,
} from "./fixtures/agentResponses";

describe("Zod API contract parity", () => {
  it("validates HealthResponse payload", () => {
    const parsed = HealthResponseSchema.parse(SAMPLE_HEALTH_RESPONSE);
    expect(parsed.status).toBe("ok");
    expect(parsed.environment).toBe("development");
  });

  it("validates SkillMetadata list and strips internal details in PublicSkillSummary", () => {
    const skills = SkillMetadataListSchema.parse(SAMPLE_SKILLS_RESPONSE);
    expect(skills).toHaveLength(2);

    const summaries = skills.map(toPublicSkillSummary);
    expect(summaries[0]).toEqual({
      name: "database",
      description: "Query employees, projects, tasks, and departments.",
      enabled: true,
      capabilities: [
        "get_employee_details",
        "get_projects",
        "get_tasks",
        "get_department_info",
      ],
    });
    expect("required_permissions" in (summaries[0] as object)).toBe(false);
    expect("depends_on_skills" in (summaries[0] as object)).toBe(false);
    expect("operations" in (summaries[0] as object)).toBe(false);
    expect("input_schema_name" in (summaries[0] as object)).toBe(false);
  });

  it("validates all eight AgentChatResponse statuses including nullable fields", () => {
    expect(AGENT_RESPONSE_STATUSES).toHaveLength(8);
    for (const status of AGENT_RESPONSE_STATUSES) {
      const payload = buildAgentResponseForStatus(status);
      const parsed = AgentChatResponseSchema.parse(payload);
      expect(parsed.status).toBe(status);
    }
  });

  it("rejects extra fields on strict request and response models", () => {
    expect(() =>
      AgentChatRequestSchema.parse({
        query: "Show active projects",
        permissions: ["db:read"],
      }),
    ).toThrow();

    const completed = buildAgentResponseForStatus("completed");
    expect(() =>
      AgentChatResponseSchema.parse({
        ...completed,
        unexpected_backend_field: true,
      }),
    ).toThrow();
  });

  it("rejects unknown status or invalid confidence values", () => {
    const completed = buildAgentResponseForStatus("completed");
    expect(() =>
      AgentChatResponseSchema.parse({
        ...completed,
        status: "unknown_status",
      }),
    ).toThrow();

    expect(() =>
      AgentChatResponseSchema.parse({
        ...completed,
        intent_result: {
          ...completed.intent_result,
          confidence: 1.5,
        },
      }),
    ).toThrow();
  });

  it("handles nullable and defaulted fields consistently with Pydantic models", () => {
    expect(LLMUsageSchema.parse({})).toEqual({
      prompt_tokens: null,
      completion_tokens: null,
      total_tokens: null,
    });

    const completed = buildAgentResponseForStatus("completed");
    const parsed = AgentChatResponseSchema.parse({
      ...completed,
      clarification_question: null,
      usage: null,
      execution_trace: {
        ...completed.execution_trace,
        guardrails: null,
      },
    });
    expect(parsed.clarification_question).toBeNull();
    expect(parsed.usage).toBeNull();
    expect(parsed.execution_trace.guardrails).toBeNull();
  });

  it("rejects unknown enum keys in partial enum records", () => {
    expect(() =>
      SkillMetadataSchema.parse({
        ...SAMPLE_SKILLS_RESPONSE[0],
        operations: {
          not_a_real_intent: {
            operation: "bad",
            entity_arg_map: {},
            query_fallback_arg: null,
            depends_on_skills: [],
            input_bindings: [],
          },
        },
      }),
    ).toThrow();
  });
});
