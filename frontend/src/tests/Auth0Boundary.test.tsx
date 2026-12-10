import type { ReactNode } from "react";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Auth0Boundary } from "../auth/Auth0Boundary";
import { configureAccessTokenProvider, requestJson } from "../api/client";
import { z } from "zod";

const mocks = vi.hoisted(() => ({
  auth: {
    isLoading: true,
    isAuthenticated: false,
    error: undefined as Error | undefined,
    user: undefined as { name?: string } | undefined,
    loginWithRedirect: vi.fn().mockResolvedValue(undefined),
    logout: vi.fn(),
    getAccessTokenSilently: vi.fn().mockResolvedValue("auth0-access-token"),
  },
  providerProps: {} as Record<string, unknown>,
}));

vi.mock("@auth0/auth0-react", () => ({
  Auth0Provider: ({ children, ...props }: { children: ReactNode; [key: string]: unknown }) => {
    mocks.providerProps = props;
    return children;
  },
  useAuth0: () => mocks.auth,
}));

function renderBoundary() {
  return render(
    <Auth0Boundary>{(auth) => auth ? <button onClick={auth.logout}>Signed in as {auth.userName}</button> : <p>Demo mode</p>}</Auth0Boundary>,
  );
}

describe("Auth0Boundary", () => {
  beforeEach(() => {
    vi.stubEnv("VITE_AUTH0_DOMAIN", "tenant.example.auth0.com");
    vi.stubEnv("VITE_AUTH0_CLIENT_ID", "spa-client");
    vi.stubEnv("VITE_AUTH0_AUDIENCE", "https://api.example.test");
    vi.stubEnv("VITE_AUTH0_LOGOUT_URI", "https://attacker.example/redirect");
    mocks.auth.isLoading = true;
    mocks.auth.isAuthenticated = false;
    mocks.auth.error = undefined;
    mocks.auth.user = undefined;
    mocks.auth.loginWithRedirect.mockClear();
    mocks.auth.logout.mockClear();
    mocks.auth.getAccessTokenSilently.mockClear();
    mocks.providerProps = {};
  });

  afterEach(() => {
    cleanup();
    configureAccessTokenProvider(null);
    vi.unstubAllEnvs();
  });

  it("configures Auth0 callback and API audience and starts redirect login", async () => {
    mocks.auth.isLoading = false;
    const view = renderBoundary();
    expect(await screen.findByRole("heading", { name: "Sign in to continue" })).toBeInTheDocument();
    expect(mocks.providerProps).toMatchObject({
      domain: "tenant.example.auth0.com",
      clientId: "spa-client",
      authorizationParams: {
        redirect_uri: `${window.location.origin}/auth/callback`,
        audience: "https://api.example.test",
        scope: "openid profile email",
      },
      cacheLocation: "memory",
      useRefreshTokens: true,
    });

    await fireEvent.click(screen.getByRole("button", { name: "Sign in with Auth0" }));
    expect(mocks.auth.loginWithRedirect).toHaveBeenCalledWith({ appState: { returnTo: "/" } });

    const onRedirectCallback = mocks.providerProps.onRedirectCallback as (state: { returnTo: string }) => void;
    onRedirectCallback({ returnTo: "/drafts?focus=latest" });
    expect(window.location.pathname + window.location.search).toBe("/drafts?focus=latest");
    view.unmount();
  });

  it("installs an in-memory access-token reader and signs out only to the app origin", async () => {
    mocks.auth.isLoading = false;
    mocks.auth.isAuthenticated = true;
    mocks.auth.user = { name: "Alex User" };
    renderBoundary();
    expect(await screen.findByRole("button", { name: "Signed in as Alex User" })).toBeInTheDocument();

    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ ok: true })));
    const response = await requestJson("/health", z.object({ ok: z.boolean() }), {
      fetchImpl: fetchMock,
    });
    expect(response.data.ok).toBe(true);
    expect(fetchMock.mock.calls[0]?.[1]?.headers).toMatchObject({
      Authorization: "Bearer auth0-access-token",
    });
    expect(mocks.auth.getAccessTokenSilently).toHaveBeenCalledWith({
      authorizationParams: { audience: "https://api.example.test" },
    });

    fireEvent.click(screen.getByRole("button", { name: "Signed in as Alex User" }));
    await waitFor(() => expect(mocks.auth.logout).toHaveBeenCalledWith({ logoutParams: { returnTo: window.location.origin } }));
  });

  it("does not load the application with partial Auth0 configuration", async () => {
    vi.stubEnv("VITE_AUTH0_AUDIENCE", "");
    renderBoundary();
    expect(await screen.findByText(/Auth0 is partially configured/i)).toBeInTheDocument();
    expect(screen.queryByText("Demo mode")).not.toBeInTheDocument();
  });

  it("preserves local demo mode when no Auth0 settings are provided", () => {
    vi.stubEnv("VITE_AUTH0_DOMAIN", "");
    vi.stubEnv("VITE_AUTH0_CLIENT_ID", "");
    vi.stubEnv("VITE_AUTH0_AUDIENCE", "");
    renderBoundary();
    expect(screen.getByText("Demo mode")).toBeInTheDocument();
  });
});
