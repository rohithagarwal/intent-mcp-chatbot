# Email Assistant (Mock Provider)

The Email Assistant is integrated with the existing `IntentDetector`, `SkillSelector`, `SkillExecutor`, custom orchestrator and React chat. The `EmailAssistantSkill` drafts from verified synthetic workplace records. Combined delayed-project report requests use the existing `ReportGenerationSkill`; generated PDF/XLSX artifacts are integrity-checked and attached by opaque artifact ID. The UI supports edit, copy, approve, mock send, cancel, delete and download.

## Persistence and ownership

Local development and tests use SQLite, with restart recovery for drafts, versions, approvals, mock deliveries and audit events. The service also supports a separate application-owned `EMAIL_DATABASE_URL` connection to PostgreSQL. It sets a fixed `email_assistant` search path and expects the additive schema in `backend/db/email_assistant_schema.sql` to be applied before startup. The read-only MCP credential is not used for email writes.

Drafts, versions, approvals, delivery results, history and audit operations are scoped to a principal from the server-side `ExecutionContext`. Request-body user IDs are not accepted. OIDC verification checks a signed bearer JWT against configured issuer, audience and JWKS, including required time and subject claims. Permissions come from backend configuration. Without an authenticated principal, production email operations fail closed.

The SQLite store applies owner fields additively to older local files. Production configuration requires explicit `EMAIL_PRODUCTION_ENABLED=true`, `EMAIL_DATABASE_URL`, OIDC issuer/audience/JWKS settings and private artifact-storage configuration. The default production state is disabled.

## Artifact access

Report artifacts are tagged to the principal that generated them. Download, attachment creation, draft edit, approval and mock-send checks use that owner, and mismatches are hidden as not found. Existing format validation, byte-size limits, opaque identifiers, path containment, symlink checks and SHA-256 validation remain in force.

`SecureArtifactStore` supports private S3-compatible storage. The app writes report bytes and a private metadata sidecar containing the owner principal, then rehydrates and verifies them after process restart. Local development retains the symlink-safe filesystem implementation. The Neon production project has a private `email-report-artifacts` bucket and a branch-scoped storage credential; configuration is saved in Render but has not been activated in a deploy or exercised by the application yet.

## Provider setup and limitations

Actual delivery is **mock-only**. A successful mock result states that no real email was sent.

The backend accepts OIDC RS256, ES256 and EdDSA JWKS tokens. The frontend integrates Auth0 Universal Login, callback/sign-out flows and audience-bound access tokens held in the SDK memory cache. Configure `VITE_AUTH0_DOMAIN`, `VITE_AUTH0_CLIENT_ID` and `VITE_AUTH0_AUDIENCE` for the frontend, plus `OIDC_ISSUER`, `OIDC_AUDIENCE` and `OIDC_JWKS_URL` for FastAPI. Register the exact callback URL (`/auth/callback`), logout URLs and web origins for local and production domains.

Current provider permissions are server-configured uniformly for authenticated users. Auth0 group/role mapping is not implemented. Synthetic workplace recipient and project data continues to use the shared dataset; no duplicate employee data was introduced. Keep production email disabled until Auth0 is configured, storage is activated and live restart/ownership tests pass.
