import { z } from "zod";
import { requestJson, type ApiRequestOptions } from "./client";

export const DemoSessionSchema = z.object({
  session_id: z.string().min(1),
  token: z.string().nullable().optional(),
  expires_at: z.string().min(1),
  ttl_seconds: z.number().nullable().optional(),
  mode: z.literal("public_demo"),
  synthetic_data: z.boolean().default(true),
});

export type DemoSession = z.infer<typeof DemoSessionSchema>;

export async function createDemoSession(options: ApiRequestOptions = {}) {
  return requestJson("/api/v1/session/demo", DemoSessionSchema, {
    ...options,
    method: "POST",
  });
}

export async function inspectDemoSession(options: ApiRequestOptions = {}) {
  return requestJson("/api/v1/session/demo", DemoSessionSchema, {
    ...options,
    method: "GET",
  });
}

export async function resetDemoSession(options: ApiRequestOptions = {}) {
  return requestJson("/api/v1/session/demo/reset", DemoSessionSchema, {
    ...options,
    method: "POST",
  });
}
