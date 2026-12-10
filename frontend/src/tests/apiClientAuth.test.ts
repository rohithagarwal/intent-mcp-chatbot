import { afterEach, describe, expect, it, vi } from "vitest";
import { z } from "zod";
import { configureAccessTokenProvider, requestJson } from "../api/client";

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
});
