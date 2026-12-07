const SAFE_REQUEST_ID_RE = /^[A-Za-z0-9._-]{1,64}$/;

/**
 * Generate a safe X-Request-ID header matching backend ^[A-Za-z0-9._-]{1,64}$ rules.
 */
export function createSafeRequestId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    const id = crypto.randomUUID();
    if (SAFE_REQUEST_ID_RE.test(id)) {
      return id;
    }
  }
  const timestamp = Date.now().toString(36);
  const randomPart = Math.random().toString(36).slice(2, 10);
  return `ui-${timestamp}-${randomPart}`.slice(0, 64);
}

export function isValidSafeRequestId(value: string): boolean {
  return SAFE_REQUEST_ID_RE.test(value);
}
