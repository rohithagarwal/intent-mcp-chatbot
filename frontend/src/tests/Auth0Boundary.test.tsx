import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { z } from "zod";
import { configureAccessTokenProvider, requestJson } from "../api/client";
import { Auth0Boundary } from "../auth/Auth0Boundary";

function renderBoundary() {
  return render(
    <Auth0Boundary>
      {(auth) =>
        auth ? (
          <div>
            <span>Session: {auth.sessionId}</span>
            <button onClick={() => void auth.logout()}>Reset Demo Session</button>
          </div>
        ) : (
          <p>Local demo fallback</p>
        )
      }
    </Auth0Boundary>,
  );
}

describe("Anonymous Demo Session Boundary", () => {
  beforeEach(() => {
    window.sessionStorage.clear();
    vi.stubEnv("VITE_API_BASE_URL", "https://api.example.test");
  });

  afterEach(() => {
    cleanup();
    configureAccessTokenProvider(null);
    vi.unstubAllEnvs();
    vi.restoreAllMocks();
    window.sessionStorage.clear();
  });

  it("automatically provisions an anonymous demo session without login and attaches bearer token", async () => {
    const expiresAt = new Date(Date.now() + 3600_000).toISOString();
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          session_id: "demo_11112222333344445555666677778888",
          token: "signed.demo.jwt.token",
          expires_at: expiresAt,
          ttl_seconds: 3600,
          mode: "public_demo",
          synthetic_data: true,
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      ),
    );

    renderBoundary();
    expect(await screen.findByText("Session: demo_11112222333344445555666677778888")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /sign in/i })).not.toBeInTheDocument();

    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );
    await requestJson("/api/v1/email/drafts", z.object({ ok: z.boolean() }));
    expect(fetchMock.mock.calls[1]?.[1]?.headers).toMatchObject({
      Authorization: "Bearer signed.demo.jwt.token",
    });
  });

  it("restores active session from sessionStorage across reload and supports reset", async () => {
    const expiresAt = new Date(Date.now() + 3600_000).toISOString();
    window.sessionStorage.setItem(
      "intent_mcp_demo_session_v1",
      JSON.stringify({
        session_id: "demo_aaaabbbbccccddddeeeeffff11112222",
        token: "persisted.demo.token",
        expires_at: expiresAt,
      }),
    );

    const fetchMock = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            session_id: "demo_aaaabbbbccccddddeeeeffff11112222",
            expires_at: expiresAt,
            mode: "public_demo",
            synthetic_data: true,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            session_id: "demo_99998888777766665555444433332222",
            token: "fresh.reset.token",
            expires_at: expiresAt,
            ttl_seconds: 3600,
            mode: "public_demo",
            synthetic_data: true,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
      );

    renderBoundary();
    expect(await screen.findByText("Session: demo_aaaabbbbccccddddeeeeffff11112222")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Reset Demo Session" }));
    await waitFor(() =>
      expect(screen.getByText("Session: demo_99998888777766665555444433332222")).toBeInTheDocument(),
    );
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("falls back to local demo mode when demo session endpoint returns 404", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response(JSON.stringify({ detail: "Anonymous demo sessions are not enabled." }), {
        status: 404,
        headers: { "Content-Type": "application/json" },
      }),
    );

    renderBoundary();
    expect(await screen.findByText("Local demo fallback")).toBeInTheDocument();
  });
});
