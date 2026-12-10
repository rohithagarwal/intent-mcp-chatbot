import { z } from "zod";
import { requestJson, type ApiRequestOptions } from "./client";
import { EmailDraftSchema, type EmailDraft } from "../schemas/apiSchemas";

const EmptySchema = z.null();
export type EmailDraftUpdate = Pick<EmailDraft, "recipient" | "cc" | "bcc" | "subject" | "body" | "tone" | "attachments">;

export async function updateEmailDraft(id: string, body: EmailDraftUpdate, options: ApiRequestOptions = {}) {
  return requestJson(`/api/v1/email/drafts/${encodeURIComponent(id)}`, EmailDraftSchema, { ...options, method: "PUT", body });
}
export async function approveEmailDraft(id: string, options: ApiRequestOptions = {}) {
  return requestJson(`/api/v1/email/drafts/${encodeURIComponent(id)}/approve`, EmailDraftSchema, { ...options, method: "POST", body: {} });
}
export async function sendEmailDraft(id: string, options: ApiRequestOptions = {}) {
  return requestJson(`/api/v1/email/drafts/${encodeURIComponent(id)}/send?idempotency_key=${encodeURIComponent(crypto.randomUUID())}`, EmailDraftSchema, { ...options, method: "POST", body: {} });
}
export async function cancelEmailDraft(id: string, options: ApiRequestOptions = {}) {
  return requestJson(`/api/v1/email/drafts/${encodeURIComponent(id)}/cancel`, EmailDraftSchema, { ...options, method: "POST", body: {} });
}
export async function deleteEmailDraft(id: string, options: ApiRequestOptions = {}) {
  return requestJson(`/api/v1/email/drafts/${encodeURIComponent(id)}`, EmptySchema, { ...options, method: "DELETE" });
}
