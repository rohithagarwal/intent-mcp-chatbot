import { afterEach, describe, expect, it, vi } from "vitest";
import { z } from "zod";
import { downloadArtifactById, downloadReportArtifact } from "../api/agentApi";
import { configureAccessTokenProvider, requestJson } from "../api/client";
import { buildCloudflareHeadersFile } from "../utils/securityHeaders";

describe("API access token provider", () => {
  afterEach(() => configureAccessTokenProvider(null));

  it("adds a bearer token supplied by the configured identity SDK", async () => {
    configureAccessTokenProvider(async () => "signed.jwt.token");
    const fetchImpl = vi.fn<typeof fetch>().mockResolvedValue(new Response("{\"ok\":true}", {
      status: 200,
      headers: { "Content-Type": "application/json" },
    }));
    await requestJson("/private", z.object({ ok: z.boolean() }), { fetchImpl });
    expect(fetchImpl).toHaveBeenCalledTimes(1);
    expect(fetchImpl.mock.calls[0]?.[1]?.headers).toMatchObject({ Authorization: "Bearer signed.jwt.token" });
  });

  it("does not add an identity header when no provider is installed", async () => {
    const fetchImpl = vi.fn<typeof fetch>().mockResolvedValue(new Response("{\"ok\":true}", {
      status: 200,
      headers: { "Content-Type": "application/json" },
    }));
    await requestJson("/public", z.object({ ok: z.boolean() }), { fetchImpl });
    expect(fetchImpl.mock.calls[0]?.[1]?.headers).not.toHaveProperty("Authorization");
  });

  it("attaches bearer token on report and attachment downloads and handles 401/403", async () => {
    configureAccessTokenProvider(async () => "signed.jwt.token");
    const artifactId = "rep_ValidReportArtifact123456";
    const fetchImpl = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(new Response("%PDF-1.4", {
        status: 200,
        headers: {
          "Content-Type": "application/pdf",
          "Content-Disposition": 'attachment; filename="delayed_projects.pdf"',
          "X-Request-ID": "req-dl-auth",
        },
      }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ detail: "Authenticated principal required." }), {
        status: 401,
        headers: { "Content-Type": "application/json" },
      }));

    const downloaded = await downloadArtifactById(artifactId, { fetchImpl });
    expect(downloaded.filename).toBe("delayed_projects.pdf");
    expect(fetchImpl.mock.calls[0]?.[1]?.headers).toMatchObject({
      Authorization: "Bearer signed.jwt.token",
    });

    await expect(downloadReportArtifact({
      artifact_id: artifactId,
      title: "Delayed",
      filename: "delayed_projects.pdf",
      report_type: "delayed_projects",
      report_format: "pdf",
      content_type: "application/pdf",
      size_bytes: 8,
      sha256: "a".repeat(64),
      record_count: 1,
      download_url: `/api/v1/reports/${artifactId}/download`,
      created_at: "2026-12-10T00:00:00Z",
      is_synthetic: true,
    }, { fetchImpl })).rejects.toMatchObject({ code: "UNAUTHORIZED", httpStatus: 401 });
  });

  it("includes Auth0 origin in CSP frame-src and connect-src when configured", () => {
    const headers = buildCloudflareHeadersFile(
      "https://api.example.test",
      "0x4AAAAA",
      "tenant.example.auth0.com",
    );
    expect(headers).toContain("worker-src 'self' blob:;");
    expect(headers).toContain("frame-src https://challenges.cloudflare.com https://tenant.example.auth0.com;");
    expect(headers).toContain("connect-src 'self' https://api.example.test https://tenant.example.auth0.com https://challenges.cloudflare.com;");

    const withoutAuth0 = buildCloudflareHeadersFile("https://api.example.test", "0x4AAAAA");
    expect(withoutAuth0).toContain("worker-src 'self';");
  });
});
