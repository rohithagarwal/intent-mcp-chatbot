import { z } from "zod";

/**
 * Runtime Zod contracts mirroring FastAPI / Pydantic v2 backend schemas.
 * Any schema change must preserve exact parity with backend models rather than
 * altering backend business contracts for frontend convenience.
 */

export const INTENT_NAMES = [
  "get_employee_details",
  "get_projects",
  "get_tasks",
  "get_customer_activity",
  "search_documents",
  "compare_projects_with_policy",
  "get_department_info",
  "generate_report",
  "draft_email",
  "generate_report_and_draft_email",
  "general_conversation",
  "ambiguous",
  "unsupported",
] as const;

export const IntentNameSchema = z.enum(INTENT_NAMES);
export type IntentName = z.infer<typeof IntentNameSchema>;

export const ENTITY_FIELD_NAMES = [
  "employee_name",
  "employee_id",
  "project_name",
  "project_id",
  "project_status",
  "department_name",
  "customer_name",
  "customer_id",
  "task_status",
  "policy_topic",
  "document_name",
  "search_query",
  "time_period",
  "report_type",
  "report_format",
  "start_date",
  "end_date",
  "group_by",
  "sort_by",
  "recipient_name",
  "recipient_email",
  "email_subject",
  "email_purpose",
  "email_tone",
  "email_body",
  "draft_id",
  "artifact_id",
] as const;

export const EntityFieldNameSchema = z.enum(ENTITY_FIELD_NAMES);
export type EntityFieldName = z.infer<typeof EntityFieldNameSchema>;

export const PROJECT_STATUSES = [
  "pending",
  "active",
  "completed",
  "on_hold",
  "delayed",
  "cancelled",
  "all",
] as const;

export const TASK_STATUSES = [
  "pending",
  "in_progress",
  "completed",
  "blocked",
  "overdue",
  "all",
] as const;

export const IntentEntitiesSchema = z.strictObject({
  employee_name: z.string().max(200).nullable().default(null),
  employee_id: z.string().max(100).nullable().default(null),
  project_name: z.string().max(200).nullable().default(null),
  project_id: z.string().max(100).nullable().default(null),
  project_status: z.enum(PROJECT_STATUSES).nullable().default(null),
  department_name: z.string().max(200).nullable().default(null),
  customer_name: z.string().max(200).nullable().default(null),
  customer_id: z.string().max(100).nullable().default(null),
  task_status: z.enum(TASK_STATUSES).nullable().default(null),
  policy_topic: z.string().max(200).nullable().default(null),
  document_name: z.string().max(200).nullable().default(null),
  search_query: z.string().max(500).nullable().default(null),
  time_period: z.string().max(100).nullable().default(null),
  report_type: z.string().max(64).nullable().default(null),
  report_format: z.string().max(32).nullable().default(null),
  start_date: z.string().max(32).nullable().default(null),
  end_date: z.string().max(32).nullable().default(null),
  group_by: z.string().max(64).nullable().default(null),
  sort_by: z.string().max(64).nullable().default(null),
  recipient_name: z.string().max(200).nullable().default(null),
  recipient_email: z.string().max(254).nullable().default(null),
  email_subject: z.string().max(200).nullable().default(null),
  email_purpose: z.string().max(500).nullable().default(null),
  email_tone: z.string().max(32).nullable().default(null),
  email_body: z.string().max(20000).nullable().default(null),
  draft_id: z.string().max(64).nullable().default(null),
  artifact_id: z.string().max(64).nullable().default(null),
});
export type IntentEntities = z.infer<typeof IntentEntitiesSchema>;

export const MissingParameterGroupSchema = z.strictObject({
  parameter_group: z.string().min(1),
  accepted_fields: z.array(EntityFieldNameSchema).min(1),
});
export type MissingParameterGroup = z.infer<typeof MissingParameterGroupSchema>;

export const IntentDetectionResultSchema = z.strictObject({
  normalized_query: z.string().min(1).max(4000),
  intent: IntentNameSchema,
  entities: IntentEntitiesSchema,
  required_parameters_missing: z.array(MissingParameterGroupSchema).default([]),
  requires_clarification: z.boolean(),
  clarification_question: z.string().max(300).nullable().default(null),
  is_supported: z.boolean(),
  confidence: z.number().min(0).max(1),
  is_low_confidence: z.boolean(),
  classification_summary: z.string().max(300).nullable().default(null),
});
export type IntentDetectionResult = z.infer<typeof IntentDetectionResultSchema>;

export const GUARDRAIL_ACTIONS = ["allow", "sanitize", "fallback", "block"] as const;
export const GuardrailActionSchema = z.enum(GUARDRAIL_ACTIONS);
export type GuardrailAction = z.infer<typeof GuardrailActionSchema>;

export const GUARDRAIL_STAGES = [
  "input",
  "retrieval_step",
  "retrieval_bundle",
  "output",
  "fallback",
] as const;
export const GuardrailStageSchema = z.enum(GUARDRAIL_STAGES);
export type GuardrailStage = z.infer<typeof GuardrailStageSchema>;

export const GUARDRAIL_CATEGORIES = [
  "clean",
  "prompt_injection",
  "jailbreak",
  "privilege_escalation",
  "tag_breakout",
  "indirect_injection",
  "secret_leakage",
  "pii_redaction",
  "grounding_violation",
  "partial_execution_mismatch",
  "malformed_output",
  "payload_size_limit",
  "guardrail_internal_error",
  "meta_discussion_advisory",
] as const;
export const GuardrailCategorySchema = z.enum(GUARDRAIL_CATEGORIES);
export type GuardrailCategory = z.infer<typeof GuardrailCategorySchema>;

export const GuardrailCheckRecordSchema = z.strictObject({
  stage: GuardrailStageSchema,
  action: GuardrailActionSchema,
  category: GuardrailCategorySchema,
  reason: z.string().min(1).max(300),
  redactions_count: z.number().int().nonnegative().default(0),
});
export type GuardrailCheckRecord = z.infer<typeof GuardrailCheckRecordSchema>;

export const GuardrailSummarySchema = z.strictObject({
  final_action: GuardrailActionSchema.default("allow"),
  blocked_stage: GuardrailStageSchema.nullable().default(null),
  blocked_category: GuardrailCategorySchema.nullable().default(null),
  pii_redactions: z.number().int().nonnegative().default(0),
  secret_findings: z.number().int().nonnegative().default(0),
  retrieval_sanitizations: z.number().int().nonnegative().default(0),
  used_grounded_fallback: z.boolean().default(false),
  checks: z.array(GuardrailCheckRecordSchema).default([]),
});
export type GuardrailSummary = z.infer<typeof GuardrailSummarySchema>;

export const SKILL_EXECUTION_STATUSES = [
  "success",
  "failed",
  "denied",
  "skipped",
  "blocked",
] as const;

export const SkillExecutionRecordSchema = z.strictObject({
  step_id: z.string(),
  skill_name: z.string(),
  operation: z.string(),
  status: z.enum(SKILL_EXECUTION_STATUSES),
  depends_on: z.array(z.string()).default([]),
  latency_ms: z.number().default(0),
  sources: z.array(z.string()).default([]),
  error: z.string().max(300).nullable().default(null),
});
export type SkillExecutionRecord = z.infer<typeof SkillExecutionRecordSchema>;

export const EXECUTION_ACTIONS = [
  "execute",
  "clarify",
  "reject_unsupported",
  "respond_direct",
  "unavailable",
  "blocked",
] as const;

export const OVERALL_TRACE_STATUSES = [
  "success",
  "partial_success",
  "failed",
  "denied",
  "no_op",
  "unavailable",
  "blocked",
] as const;

export const ExecutionTraceSchema = z.strictObject({
  trace_id: z.string(),
  request_id: z.string(),
  intent: IntentNameSchema,
  action: z.enum(EXECUTION_ACTIONS),
  selected_skills: z.array(z.string()).default([]),
  steps: z.array(SkillExecutionRecordSchema).default([]),
  sources: z.array(z.string()).default([]),
  total_latency_ms: z.number().default(0),
  overall_status: z.enum(OVERALL_TRACE_STATUSES),
  guardrails: GuardrailSummarySchema.nullable().default(null),
});
export type ExecutionTrace = z.infer<typeof ExecutionTraceSchema>;

export const LLMUsageSchema = z.object({
  prompt_tokens: z.number().int().nullable().default(null),
  completion_tokens: z.number().int().nullable().default(null),
  total_tokens: z.number().int().nullable().default(null),
});
export type LLMUsage = z.infer<typeof LLMUsageSchema>;

export const AGENT_RESPONSE_STATUSES = [
  "completed",
  "partial",
  "clarification_required",
  "unsupported",
  "unavailable",
  "denied",
  "failed",
  "blocked",
] as const;

export const AgentResponseStatusSchema = z.enum(AGENT_RESPONSE_STATUSES);
export type AgentResponseStatus = z.infer<typeof AgentResponseStatusSchema>;

export const AgentChatRequestSchema = z.strictObject({
  query: z.string().min(1).max(4000),
});
export type AgentChatRequest = z.infer<typeof AgentChatRequestSchema>;

export const REPORT_FORMATS = [
  "pdf",
  "xlsx",
  "docx",
  "pptx",
  "csv",
  "json",
  "md",
] as const;
export const ReportFormatSchema = z.enum(REPORT_FORMATS);
export type ReportFormat = z.infer<typeof ReportFormatSchema>;

export const ReportArtifactMetadataSchema = z.strictObject({
  artifact_id: z.string().regex(/^rep_[A-Za-z0-9_-]{20,48}$/),
  title: z.string().min(1).max(200),
  filename: z.string().min(1).max(160),
  report_type: z.string().min(1).max(64),
  report_format: ReportFormatSchema,
  content_type: z.string().min(1).max(120),
  size_bytes: z.number().int().positive(),
  sha256: z.string().length(64),
  record_count: z.number().int().nonnegative(),
  download_url: z.string().min(1).max(200),
  created_at: z.string().min(1).max(64),
  is_synthetic: z.literal(true).default(true),
});
export type ReportArtifactMetadata = z.infer<typeof ReportArtifactMetadataSchema>;

export const EmailDraftSchema = z.object({
  id: z.string(), recipient: z.string(), cc: z.array(z.string()).default([]), bcc: z.array(z.string()).default([]),
  subject: z.string(), body: z.string(), tone: z.string(), attachments: z.array(z.string()).default([]),
  status: z.enum(["draft_created", "awaiting_approval", "approved", "sending", "sent", "failed", "cancelled"]),
  version: z.number().int().positive(), approval_hash: z.string().nullable().optional(), created_at: z.string(), result: z.record(z.string(), z.unknown()).nullable().optional(),
});
export type EmailDraft = z.infer<typeof EmailDraftSchema>;

export const AgentChatResponseSchema = z.strictObject({
  answer: z.string(),
  status: AgentResponseStatusSchema,
  intent_result: IntentDetectionResultSchema,
  selected_skills: z.array(z.string()).default([]),
  clarification_question: z.string().nullable().default(null),
  sources: z.array(z.string()).default([]),
  generated_artifacts: z.array(ReportArtifactMetadataSchema).default([]),
  email_draft: EmailDraftSchema.nullable().default(null),
  execution_trace: ExecutionTraceSchema,
  used_synthesis_fallback: z.boolean().default(false),
  usage: LLMUsageSchema.nullable().default(null),
});
export type AgentChatResponse = z.infer<typeof AgentChatResponseSchema>;

export const HealthResponseSchema = z.object({
  status: z.literal("ok"),
  app_name: z.string(),
  version: z.string(),
  environment: z.string(),
  timestamp: z.string().min(1),
});
export type HealthResponse = z.infer<typeof HealthResponseSchema>;

export const InputBindingSchema = z.strictObject({
  source_skill: z.string().min(1),
  source_operation: z.string().min(1),
  source_output_field: z.string().min(1),
  target_input_field: z.string().min(1),
});
export type InputBinding = z.infer<typeof InputBindingSchema>;

export const SkillOperationSpecSchema = z.strictObject({
  operation: z.string().min(1),
  entity_arg_map: z.partialRecord(EntityFieldNameSchema, z.string()).default({}),
  query_fallback_arg: z.string().nullable().default(null),
  depends_on_skills: z.array(z.string()).default([]),
  input_bindings: z.array(InputBindingSchema).default([]),
});
export type SkillOperationSpec = z.infer<typeof SkillOperationSpecSchema>;

export const SkillMetadataSchema = z.strictObject({
  name: z.string(),
  description: z.string(),
  priority: z.number().int(),
  enabled: z.boolean(),
  supported_intents: z.array(IntentNameSchema),
  required_permissions: z.array(z.string()),
  depends_on_skills: z.array(z.string()),
  operations: z.partialRecord(IntentNameSchema, SkillOperationSpecSchema),
  input_schema_name: z.string(),
  output_schema_name: z.string(),
});
export type SkillMetadata = z.infer<typeof SkillMetadataSchema>;

export const SkillMetadataListSchema = z.array(SkillMetadataSchema);

export const FastAPIValidationItemSchema = z.object({
  loc: z.array(z.union([z.string(), z.number()])).optional(),
  msg: z.string(),
  type: z.string().optional(),
});

export const FastAPIErrorDetailSchema = z.object({
  detail: z.union([z.string(), z.array(FastAPIValidationItemSchema)]),
});
