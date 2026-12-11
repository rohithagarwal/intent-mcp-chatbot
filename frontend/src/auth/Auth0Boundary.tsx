import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { ApiClientError, configureAccessTokenProvider, resolveApiBaseUrl } from "../api/client";
import { createDemoSession, inspectDemoSession, resetDemoSession } from "../api/sessionApi";

const STORAGE_KEY = "intent_mcp_demo_session_v1";

interface StoredDemoSession {
  session_id: string;
  token: string;
  expires_at: string;
}

export interface AuthSessionControls {
  isAuthenticated: true;
  mode: "public_demo" | "local_demo";
  sessionId?: string;
  userName?: string;
  logout: () => Promise<void> | void;
}

function readStoredSession(): StoredDemoSession | null {
  try {
    const raw = window.sessionStorage.getItem(STORAGE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<StoredDemoSession>;
    if (!parsed.token || !parsed.session_id || !parsed.expires_at) return null;
    const expiresMs = Date.parse(parsed.expires_at);
    if (!Number.isFinite(expiresMs) || expiresMs <= Date.now() + 30_000) {
      window.sessionStorage.removeItem(STORAGE_KEY);
      return null;
    }
    return {
      session_id: parsed.session_id,
      token: parsed.token,
      expires_at: parsed.expires_at,
    };
  } catch {
    return null;
  }
}

function writeStoredSession(session: StoredDemoSession | null): void {
  try {
    if (!session) {
      window.sessionStorage.removeItem(STORAGE_KEY);
    } else {
      window.sessionStorage.setItem(STORAGE_KEY, JSON.stringify(session));
    }
  } catch {
    // Ignore storage quota or private-mode restrictions; token stays in memory.
  }
}

/**
 * Automatically establishes a short-lived, server-signed anonymous demo session
 * without requiring login, signup, or user credentials.
 *
 * Security trade-off: the opaque, restricted-permission demo token is stored in
 * tab-scoped `sessionStorage` so page reloads preserve the active demo workspace
 * while closing the tab clears it.
 */
export function Auth0Boundary({
  children,
}: {
  children: (auth: AuthSessionControls | null) => ReactNode;
}) {
  const [ready, setReady] = useState(false);
  const [sessionId, setSessionId] = useState<string | null>(null);
  const [demoModeEnabled, setDemoModeEnabled] = useState(false);
  const [initError, setInitError] = useState<string | null>(null);
  const tokenRef = useRef<string | null>(null);

  const applySession = useCallback((session: StoredDemoSession | null) => {
    tokenRef.current = session?.token ?? null;
    setSessionId(session?.session_id ?? null);
    writeStoredSession(session);
    if (session?.token) {
      configureAccessTokenProvider(async () => tokenRef.current);
    } else {
      configureAccessTokenProvider(null);
    }
  }, []);

  const initializeSession = useCallback(async () => {
    setInitError(null);
    const apiBaseUrl = resolveApiBaseUrl();
    if (!apiBaseUrl && import.meta.env.MODE === "test") {
      applySession(null);
      setDemoModeEnabled(false);
      setReady(true);
      return;
    }

    const stored = readStoredSession();
    if (stored) {
      applySession(stored);
      try {
        const verified = await inspectDemoSession();
        setDemoModeEnabled(true);
        setSessionId(verified.data.session_id);
        setReady(true);
        return;
      } catch (err) {
        if (err instanceof ApiClientError && err.httpStatus === 404) {
          applySession(null);
          setDemoModeEnabled(false);
          setReady(true);
          return;
        }
        applySession(null);
      }
    }

    try {
      const created = await createDemoSession();
      if (created.data.token) {
        applySession({
          session_id: created.data.session_id,
          token: created.data.token,
          expires_at: created.data.expires_at,
        });
        setDemoModeEnabled(true);
        setReady(true);
        return;
      }
    } catch (err) {
      if (err instanceof ApiClientError && err.httpStatus === 404) {
        applySession(null);
        setDemoModeEnabled(false);
        setReady(true);
        return;
      }
      setInitError(
        err instanceof Error
          ? err.message
          : "Unable to initialize anonymous demo session.",
      );
    }

    setReady(true);
  }, [applySession]);

  useEffect(() => {
    void initializeSession();
    return () => configureAccessTokenProvider(null);
  }, [initializeSession]);

  const handleResetSession = useCallback(async () => {
    try {
      const fresh = await resetDemoSession();
      if (fresh.data.token) {
        applySession({
          session_id: fresh.data.session_id,
          token: fresh.data.token,
          expires_at: fresh.data.expires_at,
        });
        setDemoModeEnabled(true);
        setInitError(null);
        return;
      }
    } catch {
      // Fallback: clear local state and re-initialize.
    }
    applySession(null);
    await initializeSession();
  }, [applySession, initializeSession]);

  if (!ready) {
    return (
      <main className="auth-gate" aria-live="polite">
        <section className="auth-card">
          <p className="auth-kicker">Public Demo · Synthetic Workplace Data</p>
          <h1>Starting workspace</h1>
          <p>Preparing an isolated anonymous demo session…</p>
        </section>
      </main>
    );
  }

  if (initError && !sessionId) {
    return (
      <main className="auth-gate" aria-live="polite">
        <section className="auth-card">
          <p className="auth-kicker">Public Demo · Synthetic Workplace Data</p>
          <h1>Workspace temporarily unavailable</h1>
          <p className="auth-error" role="alert">
            {initError}
          </p>
          <button
            type="button"
            className="btn btn--primary"
            onClick={() => {
              setReady(false);
              void initializeSession();
            }}
          >
            Retry connection
          </button>
        </section>
      </main>
    );
  }

  if (!demoModeEnabled || !sessionId) {
    return <>{children(null)}</>;
  }

  return (
    <>
      {children({
        isAuthenticated: true,
        mode: "public_demo",
        sessionId,
        userName: `Demo ${sessionId.slice(-6)}`,
        logout: handleResetSession,
      })}
    </>
  );
}
