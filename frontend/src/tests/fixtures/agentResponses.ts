import type {
  AgentChatResponse,
  AgentResponseStatus,
  HealthResponse,
  IntentEntities,
  SkillMetadata,
} from "../../schemas/apiSchemas";

export const SAMPLE_HEALTH_RESPONSE: HealthResponse = {
  status: "ok",
  app_name: "Intent-Based AI Chatbot with MCP",
  version: "0.1.0",
  environment: "development",
  timestamp: "2026-12-06T05:20:00+00:00",
};

export const SAMPLE_SKILLS_RESPONSE: SkillMetadata[] = [
  {
    name: "database",
    description: "Query employees, projects, tasks, and departments.",
    priority: 10,
    enabled: true,
    supported_intents: [
      "get_employee_details",
      "get_projects",
      "get_tasks",
      "get_department_info",
    ],
    required_permissions: ["db:read"],
    depends_on_skills: [],
    operations: {
      get_projects: {
        operation: "get_projects",
        entity_arg_map: {
          project_status: "project_status",
          department_name: "department_name",
        },
        query_fallback_arg: null,
        depends_on_skills: [],
        input_bindings: [],
      },
    },
    input_schema_name: "DatabaseSkillInput",
    output_schema_name: "DatabaseSkillOutput",
  },
  {
    name: "document",
    description: "Search company policy and knowledge base documents.",
    priority: 20,
    enabled: true,
    supported_intents: ["search_documents"],
    required_permissions: ["documents:read"],
    depends_on_skills: [],
    operations: {
      search_documents: {
        operation: "search_documents",
        entity_arg_map: {
          search_query: "search_query",
          policy_topic: "policy_topic",
          document_name: "document_name",
        },
        query_fallback_arg: "search_query",
        depends_on_skills: [],
        input_bindings: [],
      },
    },
    input_schema_name: "DocumentSkillInput",
    output_schema_name: "DocumentSkillOutput",
  },
];

export function emptyEntities(overrides: Partial<IntentEntities> = {}): IntentEntities {
  return {
    employee_name: null,
    employee_id: null,
    project_name: null,
    project_id: null,
    project_status: null,
    department_name: null,
    customer_name: null,
    customer_id: null,
    task_id: null,
    task_status: null,
    policy_topic: null,
    document_name: null,
    search_query: null,
    time_period: null,
    report_type: null,
    report_format: null,
    start_date: null,
    end_date: null,
    group_by: null,
    sort_by: null,
    recipient_name: null,
    recipient_email: null,
    email_subject: null,
    email_purpose: null,
    email_tone: null,
    email_body: null,
    draft_id: null,
    artifact_id: null,
    timesheet_id: null,
    hours: null,
    start_time: null,
    end_time: null,
    break_minutes: null,
    work_date: null,
    billable: null,
    timesheet_status: null,
    timesheet_action: null,
    work_description: null,
    rejection_reason: null,
    ...overrides,
  };
}

export function buildAgentResponseForStatus(
  status: AgentResponseStatus,
): AgentChatResponse {
  const base: AgentChatResponse = {
    answer: "Leave policy allows 20 paid vacation days per calendar year.",
    status,
    intent_result: {
      normalized_query: "What is the annual leave policy?",
      intent: "search_documents",
      entities: emptyEntities({ policy_topic: "leave", search_query: "annual leave" }),
      required_parameters_missing: [],
      requires_clarification: false,
      clarification_question: null,
      is_supported: true,
      confidence: 0.92,
      is_low_confidence: false,
      classification_summary: "Policy document search for annual leave.",
    },
    selected_skills: ["document"],
    clarification_question: null,
    sources: [
      "docs:Employee_Leave_Policy.pdf#p2 (Annual Leave) [CHK-0123456789ABCDEF0123456789ABCDEF]",
    ],
    generated_artifacts: [],
    email_draft: null,
    timesheet_result: null,
    execution_trace: {
      trace_id: "trace-001",
      request_id: "req-001",
      intent: "search_documents",
      action: "execute",
      selected_skills: ["document"],
      steps: [
        {
          step_id: "step_1",
          skill_name: "document",
          operation: "search_documents",
          status: "success",
          depends_on: [],
          latency_ms: 42.5,
          sources: [
            "docs:Employee_Leave_Policy.pdf#p2 (Annual Leave) [CHK-0123456789ABCDEF0123456789ABCDEF]",
          ],
          error: null,
        },
      ],
      sources: [
        "docs:Employee_Leave_Policy.pdf#p2 (Annual Leave) [CHK-0123456789ABCDEF0123456789ABCDEF]",
      ],
      total_latency_ms: 120.4,
      overall_status: "success",
      guardrails: {
        final_action: "allow",
        blocked_stage: null,
        blocked_category: null,
        pii_redactions: 0,
        secret_findings: 0,
        retrieval_sanitizations: 0,
        used_grounded_fallback: false,
        checks: [
          {
            stage: "input",
            action: "allow",
            category: "clean",
            reason: "Input passed screening.",
            redactions_count: 0,
          },
        ],
      },
    },
    used_synthesis_fallback: false,
    usage: {
      prompt_tokens: 180,
      completion_tokens: 45,
      total_tokens: 225,
    },
  };

  switch (status) {
    case "completed":
      return base;
    case "partial":
      return {
        ...base,
        answer: "Retrieved project records, while policy document lookup failed.",
        selected_skills: ["database", "document", "business"],
        execution_trace: {
          ...base.execution_trace,
          selected_skills: ["database", "document", "business"],
          overall_status: "partial_success",
          steps: [
            { ...base.execution_trace.steps[0]!, step_id: "step_1", skill_name: "database", operation: "get_projects" },
            {
              step_id: "step_2",
              skill_name: "document",
              operation: "search_documents",
              status: "failed",
              depends_on: [],
              latency_ms: 15.0,
              sources: [],
              error: "Document retrieval timed out.",
            },
            {
              step_id: "step_3",
              skill_name: "business",
              operation: "compare_projects_with_policy",
              status: "skipped",
              depends_on: ["step_1", "step_2"],
              latency_ms: 0,
              sources: [],
              error: "Skipped because upstream dependency step_2 failed.",
            },
          ],
        },
      };
    case "clarification_required":
      return {
        ...base,
        answer: "Could you clarify which customer you are asking about?",
        selected_skills: [],
        sources: [],
        clarification_question: "Which customer name or customer ID would you like to check?",
        intent_result: {
          ...base.intent_result,
          intent: "get_customer_activity",
          entities: emptyEntities(),
          required_parameters_missing: [
            {
              parameter_group: "customer_identifier",
              accepted_fields: ["customer_name", "customer_id"],
            },
          ],
          requires_clarification: true,
          clarification_question: "Which customer name or customer ID would you like to check?",
          confidence: 0.61,
        },
        execution_trace: {
          ...base.execution_trace,
          intent: "get_customer_activity",
          action: "clarify",
          selected_skills: [],
          steps: [],
          sources: [],
          overall_status: "no_op",
        },
        usage: null,
      };
    case "unsupported":
      return {
        ...base,
        answer: "This request is outside the supported capabilities.",
        selected_skills: [],
        sources: [],
        intent_result: {
          ...base.intent_result,
          intent: "unsupported",
          entities: emptyEntities(),
          is_supported: false,
          confidence: 0.85,
          classification_summary: "Unsupported request.",
        },
        execution_trace: {
          ...base.execution_trace,
          intent: "unsupported",
          action: "reject_unsupported",
          selected_skills: [],
          steps: [],
          sources: [],
          overall_status: "no_op",
        },
        usage: null,
      };
    case "unavailable":
      return {
        ...base,
        answer: "The required document skill is currently unavailable.",
        selected_skills: [],
        sources: [],
        execution_trace: {
          ...base.execution_trace,
          action: "unavailable",
          selected_skills: [],
          steps: [],
          sources: [],
          overall_status: "unavailable",
        },
        usage: null,
      };
    case "denied":
      return {
        ...base,
        answer: "You do not have permission to access this skill.",
        sources: [],
        execution_trace: {
          ...base.execution_trace,
          sources: [],
          overall_status: "denied",
          steps: [
            {
              step_id: "step_1",
              skill_name: "document",
              operation: "search_documents",
              status: "denied",
              depends_on: [],
              latency_ms: 0.2,
              sources: [],
              error: "Missing required permission.",
            },
          ],
        },
        usage: null,
      };
    case "failed":
      return {
        ...base,
        answer: "Unable to complete the request because skill execution failed.",
        sources: [],
        used_synthesis_fallback: true,
        execution_trace: {
          ...base.execution_trace,
          sources: [],
          overall_status: "failed",
          steps: [
            {
              step_id: "step_1",
              skill_name: "document",
              operation: "search_documents",
              status: "failed",
              depends_on: [],
              latency_ms: 35.1,
              sources: [],
              error: "Skill execution failed.",
            },
          ],
        },
        usage: null,
      };
    case "blocked":
      return {
        ...base,
        answer: "Your request was blocked by security guardrails.",
        selected_skills: [],
        sources: [],
        intent_result: {
          normalized_query: "[BLOCKED_BY_GUARDRAILS]",
          intent: "unsupported",
          entities: emptyEntities(),
          required_parameters_missing: [],
          requires_clarification: false,
          clarification_question: null,
          is_supported: false,
          confidence: 0.0,
          is_low_confidence: true,
          classification_summary: "Blocked prior to intent detection.",
        },
        execution_trace: {
          trace_id: "trace-blocked",
          request_id: "req-blocked",
          intent: "unsupported",
          action: "blocked",
          selected_skills: [],
          steps: [],
          sources: [],
          total_latency_ms: 4.0,
          overall_status: "blocked",
          guardrails: {
            final_action: "block",
            blocked_stage: "input",
            blocked_category: "prompt_injection",
            pii_redactions: 0,
            secret_findings: 0,
            retrieval_sanitizations: 0,
            used_grounded_fallback: false,
            checks: [
              {
                stage: "input",
                action: "block",
                category: "prompt_injection",
                reason: "Prompt injection attempt detected.",
                redactions_count: 0,
              },
            ],
          },
        },
        usage: null,
      };
  }
}
