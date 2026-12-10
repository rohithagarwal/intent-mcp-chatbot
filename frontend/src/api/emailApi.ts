import { z } from "zod";
import { requestJson, type ApiRequestOptions } from "./client";
import { EmailDraftSchema, type EmailDraft } from "../schemas/apiSchemas";

const EmptySchema = z.null();
const EmailDraftListSchema = z.array(EmailDraftSchema);
const EmailAuditListSchema = z.array(
  z.object({
    action: z.string(),
    version: z.number(),
    occurred_at: z.string(),
    details: z.string(),
  }),
);
const SentHistoryListSchema = z.array(
  z.object({
    draft_id: z.string(),
    provider: z.string().optional(),
    delivered: z.boolean().optional(),
    message_id: z.string().optional(),
    idempotency_key: z.string().optional(),
    message: z.string().optional(),
  }),
);

export type EmailDraftUpdate = Pick<
  EmailDraft,
  "recipient" | "cc" | "bcc" | "subject" | "body" | "tone" | "attachments"
>;

export async function listEmailDrafts(options: ApiRequestOptions = {}) {
  return requestJson("/api/v1/email/drafts", EmailDraftListSchema, {
    ...options,
    method: "GET",
  });
}

export async function getEmailDraftVersions(id: string, options: ApiRequestOptions = {}) {
  return requestJson(
    `/api/v1/email/drafts/${encodeURIComponent(id)}/versions`,
    EmailDraftListSchema,
    { ...options, method: "GET" },
  );
}

export async function getEmailDraftAudit(id: string, options: ApiRequestOptions = {}) {
  return requestJson(
    `/api/v1/email/drafts/${encodeURIComponent(id)}/audit`,
    EmailAuditListSchema,
    { ...options, method: "GET" },
  );
}

export async function getSentEmailHistory(options: ApiRequestOptions = {}) {
  return requestJson("/api/v1/email/sent", SentHistoryListSchema, {
    ...options,
    method: "GET",
  });
}

export async function updateEmailDraft(id: string, body: EmailDraftUpdate, options: ApiRequestOptions = {}) {
  return requestJson(`/api/v1/email/drafts/${encodeURIComponent(id)}`, EmailDraftSchema, {
    ...options,
    method: "PUT",
    body,
  });
}

export async function approveEmailDraft(id: string, options: ApiRequestOptions = {}) {
  return requestJson(`/api/v1/email/drafts/${encodeURIComponent(id)}/approve`, EmailDraftSchema, {
    ...options,
    method: "POST",
    body: {},
  });
}

export async function sendEmailDraft(id: string, options: ApiRequestOptions = {}) {
  return requestJson(
    `/api/v1/email/drafts/${encodeURIComponent(id)}/send?idempotency_key=${encodeURIComponent(crypto.randomUUID())}`,
    EmailDraftSchema,
    { ...options, method: "POST", body: {} },
  );
}

export async function cancelEmailDraft(id: string, options: ApiRequestOptions = {}) {
  return requestJson(`/api/v1/email/drafts/${encodeURIComponent(id)}/cancel`, EmailDraftSchema, {
    ...options,
    method: "POST",
    body: {},
  });
}

export async function deleteEmailDraft(id: string, options: ApiRequestOptions = {}) {
  return requestJson(`/api/v1/email/drafts/${encodeURIComponent(id)}`, EmptySchema, {
    ...options,
    method: "DELETE",
  });
}
