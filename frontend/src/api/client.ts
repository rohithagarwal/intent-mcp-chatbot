import { z } from "zod";
import { FastAPIErrorDetailSchema } from "../schemas/apiSchemas";
import type { ApiErrorCode } from "../types/chat";
import { createSafeRequestId } from "../utils/requestId";

export class ApiClientError extends Error {
  readonly code: ApiErrorCode;
  readonly httpStatus: number | null;
  readonly requestId: string | null;

  constructor(
    message: string,
    options: {
      code: ApiErrorCode;
      httpStatus?: number | null;
      requestId?: string | null;
    },
  ) {
    super(message);
    this.name = "ApiClientError";
    this.code = options.code;
    this.httpStatus = options.httpStatus ?? null;
    this.requestId = options.requestId ?? null;
  }
}

export interface ApiRequestOptions {
  baseUrl?: string;
  signal?: AbortSignal;
  requestId?: string;
  turnstileToken?: string | null;
  fetchImpl?: typeof fetch;
}

type AccessTokenProvider = () => Promise<string | null>;
let accessTokenProvider: AccessTokenProvider | null = null;
let refreshAccessTokenProvider: AccessTokenProvider | null = null;

/** Install the selected identity SDK's in-memory token reader. Tokens are never persisted here. */
export function configureAccessTokenProvider(
  provider: AccessTokenProvider | null,
  refreshProvider: AccessTokenProvider | null = null,
): void {
  accessTokenProvider = provider;
  refreshAccessTokenProvider = refreshProvider;
}

export function resolveApiBaseUrl(explicitBaseUrl?: string): string {
  const configured = explicitBaseUrl ?? import.meta.env.VITE_API_BASE_URL ?? "";
  return configured.trim().replace(/\/+$/, "");
}

function mapHttpStatusToErrorCode(status: number): ApiErrorCode {
  if (status === 401) return "UNAUTHORIZED";
  if (status === 403) return "FORBIDDEN";
  if (status === 422) return "VALIDATION_ERROR";
  if (status === 429) return "RATE_LIMITED";
  if (status === 503) return "SERVICE_UNAVAILABLE";
  if (status === 504) return "TIMEOUT";
  if (status === 502) return "UPSTREAM_ERROR";
  return "SERVER_ERROR";
}

function extractHttpErrorMessage(status: number, body: unknown): string {
  const parsed = FastAPIErrorDetailSchema.safeParse(body);
  if (parsed.success) {
    if (typeof parsed.data.detail === "string" && parsed.data.detail.trim()) {
      return parsed.data.detail.trim();
    }
    if (Array.isArray(parsed.data.detail) && parsed.data.detail.length > 0) {
      return parsed.data.detail.map((item) => item.msg).join("; ");
    }
  }
  return `Request failed with HTTP status ${status}.`;
}

export async function requestJson<TSchema extends z.ZodTypeAny>(
  path: string,
  schema: TSchema,
  options: ApiRequestOptions & {
    method?: "GET" | "POST" | "PUT" | "DELETE";
    body?: unknown;
  } = {},
): Promise<{ data: z.infer<TSchema>; requestId: string }> {
  const fetchFn = options.fetchImpl ?? fetch;
  const baseUrl = resolveApiBaseUrl(options.baseUrl);
  const url = `${baseUrl}${path.startsWith("/") ? path : `/${path}`}`;
  const clientRequestId = options.requestId ?? createSafeRequestId();

  const headers: Record<string, string> = {
    Accept: "application/json",
    "X-Request-ID": clientRequestId,
  };
  const isCreateDemoSession =
    path === "/api/v1/session/demo" && (options.method ?? "GET").toUpperCase() === "POST";
  if (accessTokenProvider && !isCreateDemoSession) {
    const accessToken = (await accessTokenProvider())?.trim();
    if (accessToken) headers.Authorization = `Bearer ${accessToken}`;
  }
  const trimmedTurnstile = options.turnstileToken?.trim();
  if (trimmedTurnstile) {
    headers["X-Turnstile-Token"] = trimmedTurnstile;
  }
  const init: RequestInit = {
    method: options.method ?? "GET",
    headers,
    signal: options.signal,
  };

  if (options.body !== undefined) {
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(options.body);
  }

  let response: Response;
  try {
    response = await fetchFn(url, init);
    if (
      response.status === 401 &&
      refreshAccessTokenProvider &&
      !path.startsWith("/api/v1/session/demo")
    ) {
      const refreshedToken = (await refreshAccessTokenProvider())?.trim();
      if (refreshedToken) {
        headers.Authorization = `Bearer ${refreshedToken}`;
        response = await fetchFn(url, init);
      }
    }
  } catch (error: unknown) {
    if (error instanceof DOMException && error.name === "AbortError") {
      throw new ApiClientError(
        "Stopped waiting for the response in the browser. Backend processing may still complete.",
        { code: "WAIT_ABORTED", requestId: clientRequestId },
      );
    }
    if (error instanceof Error && error.name === "AbortError") {
      throw new ApiClientError(
        "Stopped waiting for the response in the browser. Backend processing may still complete.",
        { code: "WAIT_ABORTED", requestId: clientRequestId },
      );
    }
    throw new ApiClientError(
      "Unable to reach the backend service. Verify the FastAPI server is running.",
      { code: "NETWORK_ERROR", requestId: clientRequestId },
    );
  }

  const responseRequestId = response.headers.get("X-Request-ID")?.trim() || clientRequestId;

  let rawJson: unknown = null;
  const contentType = response.headers.get("Content-Type") ?? "";
  if (response.status === 204) {
    rawJson = null;
  } else if (contentType.includes("application/json")) {
    try {
      rawJson = await response.json();
    } catch {
      throw new ApiClientError("Backend returned invalid JSON.", {
        code: "CONTRACT_MISMATCH",
        httpStatus: response.status,
        requestId: responseRequestId,
      });
    }
  } else {
    const fallbackText = await response.text().catch(() => "");
    if (!response.ok) {
      throw new ApiClientError(
        fallbackText.trim() || `Request failed with HTTP status ${response.status}.`,
        {
          code: mapHttpStatusToErrorCode(response.status),
          httpStatus: response.status,
          requestId: responseRequestId,
        },
      );
    }
    try {
      rawJson = JSON.parse(fallbackText);
    } catch {
      throw new ApiClientError("Backend returned a non-JSON response.", {
        code: "CONTRACT_MISMATCH",
        httpStatus: response.status,
        requestId: responseRequestId,
      });
    }
  }

  if (!response.ok) {
    throw new ApiClientError(extractHttpErrorMessage(response.status, rawJson), {
      code: mapHttpStatusToErrorCode(response.status),
      httpStatus: response.status,
      requestId: responseRequestId,
    });
  }

  const validated = schema.safeParse(rawJson);
  if (!validated.success) {
    throw new ApiClientError(
      "Backend response did not match the expected API contract.",
      {
        code: "CONTRACT_MISMATCH",
        httpStatus: response.status,
        requestId: responseRequestId,
      },
    );
  }

  return { data: validated.data, requestId: responseRequestId };
}

/**
 * Download binary/text files using the exact same Bearer accessTokenProvider
 * and safe error mapping as JSON API calls.
 */
export async function requestAuthorizedBlob(
  path: string,
  options: ApiRequestOptions = {},
): Promise<{
  blob: Blob;
  contentType: string;
  contentDisposition: string | null;
  requestId: string;
}> {
  const fetchFn = options.fetchImpl ?? fetch;
  const baseUrl = resolveApiBaseUrl(options.baseUrl);
  const url = `${baseUrl}${path.startsWith("/") ? path : `/${path}`}`;
  const clientRequestId = options.requestId ?? createSafeRequestId();

  const headers: Record<string, string> = {
    "X-Request-ID": clientRequestId,
  };
  if (accessTokenProvider) {
    const accessToken = (await accessTokenProvider())?.trim();
    if (accessToken) headers.Authorization = `Bearer ${accessToken}`;
  }

  let response: Response;
  try {
    response = await fetchFn(url, {
      method: "GET",
      headers,
      signal: options.signal,
    });
    if (response.status === 401 && refreshAccessTokenProvider) {
      const refreshedToken = (await refreshAccessTokenProvider())?.trim();
      if (refreshedToken) {
        headers.Authorization = `Bearer ${refreshedToken}`;
        response = await fetchFn(url, {
          method: "GET",
          headers,
          signal: options.signal,
        });
      }
    }
  } catch (error: unknown) {
    if (
      (error instanceof DOMException || error instanceof Error) &&
      error.name === "AbortError"
    ) {
      throw new ApiClientError(
        "Stopped waiting for the download in the browser.",
        { code: "WAIT_ABORTED", requestId: clientRequestId },
      );
    }
    throw new ApiClientError("Unable to download report artifact.", {
      code: "NETWORK_ERROR",
      requestId: clientRequestId,
    });
  }

  const responseRequestId =
    response.headers.get("X-Request-ID")?.trim() || clientRequestId;

  if (!response.ok) {
    let message = `Report download failed (HTTP ${response.status}).`;
    const ct = response.headers.get("Content-Type") ?? "";
    if (ct.includes("application/json")) {
      const body = await response.json().catch(() => null);
      if (body !== null) {
        message = extractHttpErrorMessage(response.status, body);
      }
    }
    throw new ApiClientError(message, {
      code: mapHttpStatusToErrorCode(response.status),
      httpStatus: response.status,
      requestId: responseRequestId,
    });
  }

  const blob = await response.blob();
  return {
    blob,
    contentType: response.headers.get("Content-Type") ?? blob.type,
    contentDisposition: response.headers.get("Content-Disposition"),
    requestId: responseRequestId,
  };
}
