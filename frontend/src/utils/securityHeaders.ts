export function resolveStrictBackendOrigin(rawApiBaseUrl: string): string | null {
  const trimmed = rawApiBaseUrl.trim();
  if (!trimmed) {
    return null;
  }

  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    throw new Error(
      `Invalid VITE_API_BASE_URL "${trimmed}": expected an HTTPS URL such as https://api.example.com.`,
    );
  }

  const isLocalHttp =
    parsed.protocol === "http:" &&
    (parsed.hostname === "127.0.0.1" || parsed.hostname === "localhost");
  if (parsed.protocol !== "https:" && !isLocalHttp) {
    throw new Error(
      `Insecure VITE_API_BASE_URL protocol "${parsed.protocol}": production Cloudflare Pages builds require https://.`,
    );
  }

  return parsed.origin;
}

export function resolveStrictAuth0Origin(rawAuth0Domain: string): string | null {
  const trimmed = rawAuth0Domain.trim();
  if (!trimmed) return null;
  const candidate = /^https:\/\//i.test(trimmed) ? trimmed : `https://${trimmed}`;
  let parsed: URL;
  try {
    parsed = new URL(candidate);
  } catch {
    throw new Error(`Invalid VITE_AUTH0_DOMAIN "${trimmed}": expected a host name or HTTPS URL.`);
  }
  if (parsed.protocol !== "https:" || !parsed.hostname || parsed.username || parsed.password || parsed.pathname !== "/" || parsed.search || parsed.hash) {
    throw new Error("VITE_AUTH0_DOMAIN must be an HTTPS origin without a path, credentials, query, or fragment.");
  }
  return parsed.origin;
}

export function buildCloudflareHeadersFile(
  rawApiBaseUrl = "",
  rawTurnstileSiteKey = "",
  rawAuth0Domain = "",
): string {
  const backendOrigin = resolveStrictBackendOrigin(rawApiBaseUrl);
  const auth0Origin = resolveStrictAuth0Origin(rawAuth0Domain);
  const turnstileEnabled = rawTurnstileSiteKey.trim().length > 0;
  const turnstileOrigin = "https://challenges.cloudflare.com";

  const scriptSrc = turnstileEnabled ? `'self' ${turnstileOrigin}` : "'self'";
  const frameSources: string[] = [];
  if (turnstileEnabled) frameSources.push(turnstileOrigin);
  if (auth0Origin && !frameSources.includes(auth0Origin)) frameSources.push(auth0Origin);
  const frameSrc = frameSources.length > 0 ? frameSources.join(" ") : "'none'";
  const connectSources = ["'self'"];
  if (backendOrigin && backendOrigin !== "null") {
    connectSources.push(backendOrigin);
  }
  if (auth0Origin && !connectSources.includes(auth0Origin)) {
    connectSources.push(auth0Origin);
  }
  if (turnstileEnabled) {
    connectSources.push(turnstileOrigin);
  }

  const workerSrc = auth0Origin || turnstileEnabled ? "'self' blob:" : "'self'";
  const csp = [
    "default-src 'self'",
    `script-src ${scriptSrc}`,
    `worker-src ${workerSrc}`,
    "style-src 'self'",
    "img-src 'self' data:",
    "font-src 'self'",
    `connect-src ${connectSources.join(" ")}`,
    `frame-src ${frameSrc}`,
    "frame-ancestors 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "object-src 'none'",
  ].join("; ");

  return [
    "/*",
    "  X-Content-Type-Options: nosniff",
    "  X-Frame-Options: DENY",
    "  Referrer-Policy: strict-origin-when-cross-origin",
    "  Permissions-Policy: camera=(), microphone=(), geolocation=()",
    `  Content-Security-Policy: ${csp}`,
    "",
    "/assets/*",
    "  Cache-Control: public, max-age=31536000, immutable",
    "",
  ].join("\n");
}
