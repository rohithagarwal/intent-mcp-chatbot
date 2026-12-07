export const MAX_QUERY_LENGTH = 4000;

const CONTROL_CHARS_RE = /[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/g;
const WHITESPACE_RE = /\s+/g;

export type QueryValidationResult =
  | { ok: true; normalizedQuery: string }
  | { ok: false; error: string };

/**
 * Mirror backend validate_and_normalize_query:
 * 1. Enforce max 4000 characters on the raw input.
 * 2. Strip control characters, collapse whitespace, and trim.
 * 3. Reject empty / whitespace-only inputs.
 */
export function validateAndNormalizeQuery(rawQuery: string): QueryValidationResult {
  if (typeof rawQuery !== "string") {
    return { ok: false, error: "Query must be a string." };
  }
  if (rawQuery.length > MAX_QUERY_LENGTH) {
    return {
      ok: false,
      error: `Query exceeds the maximum length of ${MAX_QUERY_LENGTH} characters.`,
    };
  }
  const cleaned = rawQuery.replace(CONTROL_CHARS_RE, " ");
  const normalized = cleaned.replace(WHITESPACE_RE, " ").trim();
  if (!normalized) {
    return { ok: false, error: "Please enter a non-empty question or message." };
  }
  return { ok: true, normalizedQuery: normalized };
}
