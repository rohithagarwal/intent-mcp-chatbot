# Next Phase Handoff

## Active scope: Email Assistant production readiness

The existing Prompt 2 implementation is preserved: custom intent/skill integration, shared synthetic workplace records, grounded email drafts, report-to-email composition, PDF/XLSX attachment validation, React draft card, version-bound approvals, mock-only delivery, idempotency and audit history.

### Completed in current work

- Added OIDC JWT verification (RS256, ES256, EdDSA) and authenticated principal propagation in `ExecutionContext`.
- Added principal ownership to email drafts, approval/delivery/audit operations and report artifacts; SQLite gets an additive migration.
- Added PostgreSQL support for the email service using a fixed `email_assistant` search path and a separate application URL.
- Added explicit production gating. `EMAIL_PRODUCTION_ENABLED` is off unless intentionally set and configuration validation requires PostgreSQL plus OIDC issuer/audience/JWKS.
- Added private S3-compatible report artifact persistence with owner sidecars, integrity checks and restart rehydration; fake-S3 restart/ownership tests exercise it.
- Added Auth0 React Universal Login, callback URL handling, sign-out, memory-only access-token retrieval and app sign-in gating when Auth0 is configured. The SPA obtains an Auth0 access token for the configured custom API audience and attaches it as a bearer token.
- The FastAPI OIDC verifier accepts Auth0-compatible issuer/audience/JWKS settings and derives principal IDs from the verified issuer and subject. Added API-level tests for authenticated draft creation, expired/forged tokens and cross-user denial.
- Applied the additive email schema to Neon project's `production` branch. A live SQL query connected as `email_app_role` and confirmed it can read email drafts, has schema USAGE, and has no schema CREATE or `public` CREATE privilege. Stored its connection URL in Render `EMAIL_DATABASE_URL` without deploying.
- Created a private Neon `email-report-artifacts` bucket and a scoped `storage:read`/`storage:write` credential. Saved bucket, endpoint, region and credentials as Render secret variables without deploying.
- Neon branch inspection confirms the expected email tables, indexes and private bucket exist. Neon Auth is not enabled on the branch. Live app-level S3 upload/download and PostgreSQL process-restart tests remain pending.
- Auth0 frontend and bearer-token API integration are implemented locally. Backend tests include signed Auth0-style access, expiry/signature rejection and cross-user denial; Auth0-specific tests: 13 passed. Full backend regression: 390 passed, 5 deselected. Frontend: 53 passed (14 files); typecheck and production build passed. Auth0 CSP source support is included.

### Required user authorization / decisions

1. Auth0 is configured: `Intent MCP Chatbot API` uses audience `https://intent-mcp-chatbot-api`, RS256 and a 3600-second access-token lifetime. The existing `Default App` was repurposed with user approval, authorized for the API without custom scopes, and registered for the local and Pages callback/logout/origin URLs. The SPA client ID is public configuration; no client secret is used.
2. Cloudflare Pages production settings now contain the Auth0 domain, client ID, API audience and logout URI. Render has the issuer, audience and JWKS URL saved without deployment; `EMAIL_PRODUCTION_ENABLED=false` is explicit. Both providers' settings take effect only on a future deployment. The exact public frontend is `https://intent-mcp-chatbot.pages.dev`; the API is `https://intent-mcp-chatbot-api.onrender.com`.

Do not ask for database passwords in chat. The restricted database URL has already been placed in Render's secret environment without a deploy. GitHub and Render integrations are connected; the matching GitHub repo is `rohithagarwal/intent-mcp-chatbot`, and the Render API service tracks `main` with auto-deploy on commit. Reviewed changes are committed and pushed to `codex/email-assistant-production-readiness` at `ec7660a44ac5c308941eabb508452c5dce05366c`; `main` was not changed and no deployment was triggered. The existing untracked `artifacts/` directory was excluded.

### Still blocked / do not enable

- Production Email operations are disabled. No deploy has run.
- The live Neon Object Storage bucket and Render secrets are configured, but the deployed app has not exercised S3 upload/download or restart recovery. Verify this after identity setup before enabling the production flag.
- No production authenticated ownership test, Neon-backed application restart test, deployed React workflow, or production mock delivery has been executed.
- Auth0 app permissions are server-configured and uniform; group/role mapping is missing.
- The live Gemini classification succeeded in a prior check for the combined delayed-project PDF and email request; that is separate from the structured intent and is not evidence for a deployed end-to-end workflow.
- A real Auth0 authorization-code login and callback has not yet been tested. Render and Pages still serve their current `main` deployment, which does not include the unmerged feature branch.

Keep actual delivery mock-only. Do not start Prompt 3. Before any merge or deployment, run live Auth0 login/callback, Neon-backed restart, private object-storage, deployed ownership and authenticated React workflow checks, then rerun the entire backend/frontend suite, typecheck and build. The final user-facing success string must only be reported after the mock workflow actually succeeds: “Mock delivery successful — no real email was sent.”

Prompt 3 remains Timesheet Management. Reuse the existing synthetic `timesheets` dataset and read-only MCP/database path; do not start it until Prompt 2 production readiness is completed or the user changes scope.
