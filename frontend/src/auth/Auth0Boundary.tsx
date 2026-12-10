import { useEffect, useState, type ReactNode } from "react";
import { Auth0Provider, useAuth0 } from "@auth0/auth0-react";
import { configureAccessTokenProvider } from "../api/client";

export interface AuthSessionControls {
  isAuthenticated: true;
  userName?: string;
  logout: () => void;
}

interface Auth0Config {
  domain: string;
  clientId: string;
  audience: string;
}

function readAuth0Config(): Auth0Config | null {
  const domain = import.meta.env.VITE_AUTH0_DOMAIN?.trim();
  const clientId = import.meta.env.VITE_AUTH0_CLIENT_ID?.trim();
  const audience = import.meta.env.VITE_AUTH0_AUDIENCE?.trim();
  if (!domain && !clientId && !audience) return null;
  if (!domain || !clientId || !audience) {
    throw new Error("Auth0 requires VITE_AUTH0_DOMAIN, VITE_AUTH0_CLIENT_ID, and VITE_AUTH0_AUDIENCE.");
  }
  return { domain, clientId, audience };
}

function normalizeDomain(domain: string): string {
  return domain.replace(/^https?:\/\//i, "").replace(/\/+$/, "");
}

function onRedirectCallback(appState?: { returnTo?: string }): void {
  const requestedPath = appState?.returnTo ?? "/";
  const returnTo = requestedPath.startsWith("/") && !requestedPath.startsWith("//")
    ? requestedPath
    : "/";
  window.history.replaceState({}, document.title, returnTo);
  window.dispatchEvent(new PopStateEvent("popstate"));
}

export function Auth0Boundary({ children }: { children: (auth: AuthSessionControls | null) => ReactNode }) {
  let config: Auth0Config | null;
  try {
    config = readAuth0Config();
  } catch {
    return <AuthStatus message="Auth0 is partially configured. Sign-in is unavailable until the application settings are complete." />;
  }
  if (!config) return <>{children(null)}</>;

  return (
    <Auth0Provider
      domain={normalizeDomain(config.domain)}
      clientId={config.clientId}
      authorizationParams={{
        redirect_uri: `${window.location.origin}/auth/callback`,
        audience: config.audience,
        scope: "openid profile email",
      }}
      cacheLocation="memory"
      useRefreshTokens
      onRedirectCallback={onRedirectCallback}
    >
      <AuthenticatedContent config={config}>{children}</AuthenticatedContent>
    </Auth0Provider>
  );
}

function AuthenticatedContent({
  config,
  children,
}: {
  config: Auth0Config;
  children: (auth: AuthSessionControls | null) => ReactNode;
}) {
  const {
    isLoading,
    isAuthenticated,
    error,
    user,
    loginWithRedirect,
    logout,
    getAccessTokenSilently,
  } = useAuth0();
  const [tokenReaderReady, setTokenReaderReady] = useState(false);
  const [loginError, setLoginError] = useState<string | null>(null);

  useEffect(() => {
    if (!isAuthenticated) {
      configureAccessTokenProvider(null);
      setTokenReaderReady(false);
      return;
    }
    configureAccessTokenProvider(async () => await getAccessTokenSilently({
      authorizationParams: { audience: config.audience },
    }) ?? null);
    setTokenReaderReady(true);
    return () => configureAccessTokenProvider(null);
  }, [config.audience, getAccessTokenSilently, isAuthenticated]);

  if (isLoading || (isAuthenticated && !tokenReaderReady)) {
    return <AuthStatus message="Checking your secure session…" />;
  }
  if (error && isAuthenticated) {
    return <AuthStatus message="Sign-in could not be completed. Please try again." />;
  }
  if (!isAuthenticated) {
    return (
      <main className="auth-screen">
        <section className="auth-card" aria-labelledby="auth-title">
          <p className="auth-eyebrow">Secure workspace</p>
          <h1 id="auth-title">Sign in to continue</h1>
          <p>Your account is used to protect email drafts, approvals, reports, and audit history.</p>
          {error || loginError ? <p className="auth-error" role="alert">{loginError ?? error?.message}</p> : null}
          <button
            className="btn btn--primary"
            type="button"
            onClick={() => {
              setLoginError(null);
              void loginWithRedirect({ appState: { returnTo: `${window.location.pathname}${window.location.search}${window.location.hash}` } })
                .catch(() => setLoginError("Auth0 sign-in could not be started. Please try again."));
            }}
          >
            Sign in with Auth0
          </button>
        </section>
      </main>
    );
  }

  return children({
    isAuthenticated: true,
    userName: typeof user?.name === "string" ? user.name : undefined,
    logout: () => {
      const configured = import.meta.env.VITE_AUTH0_LOGOUT_URI?.trim();
      let returnTo = window.location.origin;
      if (configured) {
        try {
          const candidate = new URL(configured, window.location.origin);
          if (candidate.origin === window.location.origin) returnTo = candidate.toString();
        } catch {
          returnTo = window.location.origin;
        }
      }
      void logout({ logoutParams: { returnTo } });
    },
  });
}

function AuthStatus({ message }: { message: string }) {
  return <main className="auth-screen"><p role="status">{message}</p></main>;
}
