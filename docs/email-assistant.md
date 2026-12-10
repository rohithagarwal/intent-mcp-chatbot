# Email Assistant (Mock Provider)

The Email Assistant is integrated with the existing `IntentDetector`, `SkillSelector`, `SkillExecutor`, custom orchestrator and React chat. The `EmailAssistantSkill` drafts from verified synthetic workplace records. Combined delayed-project report requests use the existing `ReportGenerationSkill`; generated PDF/XLSX artifacts are integrity-checked and attached by opaque artifact ID. The UI supports edit, copy, approve, mock send, cancel, delete and download.

## Persistence and ownership

Local development and tests use SQLite, with restart recovery for drafts, versions, approvals, mock deliveries and audit events. The service also supports a separate application-owned `EMAIL_DATABASE_URL` connection to PostgreSQL via `psycopg_pool.ConnectionPool` (with `check=ConnectionPool.check_connection` for Neon scale-to-zero recovery, fixed `email_assistant` search path, authoritative DB-backed reads with zero stale in-memory cache, and pool closure at shutdown). The read-only MCP credential is not used for email writes.

Drafts, versions, approvals, delivery results, history and audit operations are scoped to a principal from the server-side `ExecutionContext`. Request-body user IDs are not accepted. OIDC verification checks a signed bearer JWT against configured issuer, audience and JWKS, including required time and subject claims. Permissions come from backend configuration. Without an authenticated principal, production email and production report generation/downloads fail closed (`local-demo` fallback is restricted strictly to non-production environments when OIDC is unconfigured).

## Artifact access & authenticated downloads

Report artifacts are tagged to the principal that generated them. Frontend artifact and attachment downloads (`downloadReportArtifact`, `downloadArtifactById` in `agentApi.ts`, and `EmailDraftCard.tsx`) route through `requestAuthorizedBlob()` in `client.ts` so the Auth0 `Authorization: Bearer` header is attached consistently without storing tokens in `localStorage`/`sessionStorage`. Download, attachment creation, draft edit, approval and mock-send checks enforce `owner_principal`, and mismatches are hidden as not found.

`SecureArtifactStore` separates temporary local filesystem expiration (`REPORTS_TTL_SECONDS`, default 3600s) from durable S3-compatible retention (`EMAIL_ARTIFACT_BUCKET`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_ENDPOINT_URL_S3`, `AWS_REGION`), keeping persisted draft attachments readable beyond 1 hour and providing `cleanup_unreferenced_s3_artifacts()` for orphaned objects.

## Required Environment Variables (Names Only)

- **Backend OIDC & Email Production:** `EMAIL_PRODUCTION_ENABLED`, `EMAIL_DATABASE_URL`, `EMAIL_DATABASE_PATH`, `OIDC_ISSUER`, `OIDC_AUDIENCE`, `OIDC_JWKS_URL`, `AGENT_GRANTED_PERMISSIONS` (`db:read`, `documents:read`, `business:execute`, `reports:generate`, `email:draft`, `email:approve`, `email:send`).
- **Private S3 / Neon Object Storage:** `EMAIL_ARTIFACT_BUCKET`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_ENDPOINT_URL_S3`, `AWS_REGION`.
- **Frontend Auth0 SPA:** `VITE_AUTH0_DOMAIN`, `VITE_AUTH0_CLIENT_ID`, `VITE_AUTH0_AUDIENCE`, `VITE_AUTH0_LOGOUT_URI` (CSP `connect-src` and `frame-src` automatically include `VITE_AUTH0_DOMAIN` via `securityHeaders.ts`).

## Provider setup and limitations

Actual delivery is **mock-only**. A successful mock result states that no real email was sent.

The backend accepts OIDC RS256, ES256 and EdDSA JWKS tokens. The frontend integrates Auth0 Universal Login, callback/sign-out flows and audience-bound access tokens held in the SDK memory cache. The Auth0 API/client are configured for issuer `https://dev-8r3smhr7tskl5b61.us.auth0.com/` and audience `https://intent-mcp-chatbot-api`; local and Pages callback, logout and origin URLs are registered. Render OIDC variables and Cloudflare Pages public build variables are saved without deploying. A live end-user sign-in/callback and deployed API request remain unverified.

Current provider permissions are server-configured uniformly for authenticated users. Auth0 group/role mapping is not implemented. Synthetic workplace recipient and project data continues to use the shared dataset; no duplicate employee data was introduced. Keep production email disabled until the configured Auth0 flow, storage, restart and ownership behavior are verified against a deployment.
