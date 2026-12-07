import { describe, expect, it } from "vitest";
import { isValidChunkId, parseSourceAttribution } from "../utils/citations";
import { validateAndNormalizeQuery } from "../utils/queryValidation";
import { createSafeRequestId, isValidSafeRequestId } from "../utils/requestId";

describe("citation parser", () => {
  it("parses real document citations with page number, section, and chunk ID", () => {
    const raw =
      "docs:Audit_Retention.pdf#p3 (Retention Schedule) [CHK-0123456789ABCDEF0123456789ABCDEF]";
    const parsed = parseSourceAttribution(raw);
    expect(parsed).toEqual({
      raw,
      kind: "document",
      isSynthetic: false,
      documentName: "Audit_Retention.pdf",
      pageNumber: 3,
      section: "Retention Schedule",
      chunkId: "CHK-0123456789ABCDEF0123456789ABCDEF",
    });
  });

  it("parses synthetic pageless document citations", () => {
    const raw =
      "synthetic_demo_docs:Leave_Policy.md (Annual Leave) [CHK-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA]";
    const parsed = parseSourceAttribution(raw);
    expect(parsed.kind).toBe("document");
    expect(parsed.isSynthetic).toBe(true);
    expect(parsed.pageNumber).toBeNull();
    expect(parsed.section).toBe("Annual Leave");
    expect(parsed.chunkId).toBe("CHK-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA");
  });

  it("preserves non-document database and API source labels cleanly", () => {
    const raw = "synthetic_demo_db:projects";
    const parsed = parseSourceAttribution(raw);
    expect(parsed).toEqual({
      raw,
      kind: "other",
      isSynthetic: true,
      documentName: null,
      pageNumber: null,
      section: null,
      chunkId: null,
    });
  });

  it("validates 128-bit uppercase hex chunk IDs strictly", () => {
    expect(isValidChunkId("CHK-0123456789ABCDEF0123456789ABCDEF")).toBe(true);
    expect(isValidChunkId("CHK-0123456789abcdef0123456789abcdef")).toBe(false);
    expect(isValidChunkId("CHK-0123456789ABCDEF")).toBe(false);
  });
});

describe("query validation and request ID helpers", () => {
  it("normalizes whitespace and rejects blank or overlong queries", () => {
    expect(validateAndNormalizeQuery("   Show   all\tprojects\n")).toEqual({
      ok: true,
      normalizedQuery: "Show all projects",
    });
    expect(validateAndNormalizeQuery("   \t\n  ").ok).toBe(false);
    expect(validateAndNormalizeQuery("a".repeat(4001)).ok).toBe(false);
  });

  it("generates backend-safe X-Request-ID headers", () => {
    const reqId = createSafeRequestId();
    expect(isValidSafeRequestId(reqId)).toBe(true);
  });
});
