# 15 — Frontend Code Tour

> **Goal:** Understand how the React `18.3` + TypeScript `5.7` + Zod `4.6` SPA renders the chat workspace safely, handles Turnstile bot verification and Render cold starts, and enforces strict runtime API contracts.

---

## 1. Directory Map of `frontend/src/`

```text
frontend/src/
|-- main.tsx                      # Mounts <App /> on #root; imports design tokens & CSS
|-- App.tsx                       # Composes ChatProvider + 2-column ChatWorkspace
|-- api/
|   |-- client.ts                 # requestJson(), ApiClientError, AbortError/HTTP mapping
|   `-- agentApi.ts               # fetchHealth(), fetchSkills(), fetchPublicSkillSummaries(), sendChatQuery()
|-- schemas/apiSchemas.ts         # Strict Zod v4 runtime contracts matching FastAPI Pydantic v2
|-- types/chat.ts                 # ChatTurn union, ApiErrorCode, toPublicSkillSummary()
|-- state/chatContext.tsx         # chatReducer, ChatProvider, cold-start retry loop, Turnstile reset
|-- utils/
|   |-- queryValidation.ts        # Mirrors backend control-char scrub & 4,000-char limit
|   |-- requestId.ts              # Safe X-Request-ID generation (^[A-Za-z0-9._-]{1,64}$)
|   |-- citations.ts              # Parses backend source strings into badge chips
|   `-- securityHeaders.ts        # Build-time _headers CSP generator for Cloudflare Pages
|-- components/
|   |-- HeaderBar.tsx             # Health status pill, refresh status, clear transcript
|   |-- SkillsSidebar.tsx         # Read-only capability list (Available / Unavailable)
|   |-- ChatTimeline.tsx          # Welcome starter chips, MessageBubble list, loading + Stop waiting
|   |-- ChatComposer.tsx          # Textarea, Enter/Shift+Enter, char counter, TurnstileWidget
|   |-- TurnstileWidget.tsx       # Explicit Cloudflare Turnstile widget loader & auto-reset
|   |-- MessageBubble.tsx         # Renders user, assistant, or assistant_error turns
|   |-- StatusBanner.tsx          # Exhaustive 8-status badge + Deterministic fallback badge
|   |-- ClarificationCard.tsx     # Missing parameter groups + "Edit previous query" prefill
|   |-- CitationsPanel.tsx        # Parsed source badges + clipboard Copy (hidden when blocked)
|   |-- GuardrailsPanel.tsx       # Summary badges + expandable GuardrailCheckRecord list
|   |-- ExecutionTracePanel.tsx   # Collapsible DAG steps, intent, indicative confidence, tokens
|   `-- ErrorBanner.tsx           # Typed error titles, HTTP badge, Retry query action
`-- styles/
    |-- tokens.css                # Design tokens (palette, typography, radii, shadows)
    `-- app.css                   # Responsive layout (desktop split grid + <=600px mobile rules)
```

---

## 2. Strict API Client & Zod Contracts (`api/client.ts`, `agentApi.ts`, `schemas/apiSchemas.ts`)

1. **Zero Client-Side Permissions (`agentApi.ts:L47-76`):** `sendChatQuery()` validates `rawQuery` via `validateAndNormalizeQuery()` and parses `{ query }` through `AgentChatRequestSchema` (`z.strictObject({ query: z.string().min(1).max(4000) })`). Neither permissions nor conversation history can ever be transmitted.
2. **Strict Response Parsing (`schemas/apiSchemas.ts`):** Every API response schema (`/health`, `/api/v1/agent/skills`, `/api/v1/agent/chat`) uses `z.strictObject(...)`. If the backend adds or renames an unexpected field, `requestJson()` rejects cleanly with `ApiClientError(code="CONTRACT_MISMATCH")`.
3. **Browser Cancellation Distinction (`client.ts:L98-115`):** Pressing `"Stop waiting"` calls `AbortController.abort()`, which maps to `code="WAIT_ABORTED"` with message: *"Stopped waiting for the response in the browser. Backend processing may still complete."* — accurately informing the user instead of claiming the server aborted SQL/LLM execution.

---

## 3. State Management, Cold Starts & Turnstile (`state/chatContext.tsx` & `TurnstileWidget.tsx`)

`ChatProvider` (`chatContext.tsx:L236-L493`) manages all UI state in `chatReducer`:

- **Cold-Start Render Retry Flow (`loadMetadataAttempt`, `L287-L320`):** On initial page load, `useEffect` fetches `GET /health` and `GET /api/v1/agent/skills` via `Promise.allSettled`. If Render Free is asleep, `ChatProvider` retries cleanly across `DEFAULT_COLD_START_RETRY_DELAYS_MS = [5000, 10000, 15000, 20000, 20000, 20000]` (~90s cumulative window), showing live countdown progress inside `HeaderBar`! *(Note: when tests inject a custom `apiClient` without `coldStartRetryDelaysMs`, delays default to `[]` so Vitest doesn't hang!)*
- **Single-Submission Lock (`L370-L376`):** `isSubmittingRef`, `state.inFlight.active`, and `abortControllerRef` prevent accidental double-submits.
- **Single-Use Turnstile Integration (`TurnstileWidget.tsx:L76-155`, `chatContext.tsx:L384-462`):**
  - Renders Turnstile explicitly (`?render=explicit`) with `theme: "light"` and `action: "chat_query"`.
  - If `VITE_TURNSTILE_SITE_KEY` is configured and `turnstileToken` is null, `submitQuery` shows a validation prompt before issuing network requests.
  - Inside `finally` of every `submitQuery()` completion/error, increments `turnstileResetKey`, causing `TurnstileWidget` to reset and mint a fresh single-use token automatically!

---

## 4. UI Security & XSS Defenses

1. **No `dangerouslySetInnerHTML` Anywhere:** Every component renders answers, citations, trace fields, and errors strictly through React text nodes (`{response.answer}`), automatically HTML-escaping `<script>`, `<img>`, and `<svg>` injection attempts (explicitly verified in `SecurityAndXss.test.tsx`).
2. **Metadata Projection (`toPublicSkillSummary`, `types/chat.ts:L15-22`):** `SkillsSidebar.tsx` displays only skill `name`, `description`, `enabled` (`"Available"` / `"Unavailable"`), and human-readable capability labels — omitting internal permission strings (`db:read`), dependency lists, and schema names.
3. **Build-Time Cloudflare CSP (`vite.config.ts` + `utils/securityHeaders.ts:L28-72`):** During `vite build`, `cloudflareHeadersPlugin` calls `buildCloudflareHeadersFile(VITE_API_BASE_URL, VITE_TURNSTILE_SITE_KEY)` to generate `dist/_headers`, strictly locking `script-src`, `frame-src`, and `connect-src` only to `'self'`, the configured HTTPS backend origin, and (when enabled) `https://challenges.cloudflare.com`, plus `frame-ancestors 'none'` and `object-src 'none'`.

**Next:** [16 — API Reference and Data Flow](16-api-reference-and-data-flow.md)
