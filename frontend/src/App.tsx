import { useCallback, useEffect, useState } from "react";
import { listEmailDrafts } from "./api/emailApi";
import { getTimesheetSummary, listTimesheets } from "./api/timesheetApi";
import { ChatComposer } from "./components/ChatComposer";
import { ChatTimeline } from "./components/ChatTimeline";
import { EmailDraftCard } from "./components/EmailDraftCard";
import { HeaderBar } from "./components/HeaderBar";
import { QuickPromptsDrawer } from "./components/QuickPromptsDrawer";
import { SkillsSidebar } from "./components/SkillsSidebar";
import { TimesheetEntryItem, TimesheetSummaryStrip } from "./components/TimesheetCard";
import type { AuthSessionControls } from "./auth/Auth0Boundary";
import type { EmailDraft, TimesheetEntry, TimesheetSummary } from "./schemas/apiSchemas";
import {
  ChatProvider,
  useChatContext,
  type ChatApiClient,
} from "./state/chatContext";

function ChatWorkspace({ auth }: { auth?: AuthSessionControls }) {
  const {
    state,
    turnstileSiteKey,
    turnstileResetKey,
    setTurnstileToken,
    setDraftQuery,
    submitQuery,
    stopWaiting,
    clearSession,
    refreshMetadata,
  } = useChatContext();
  const [capabilitiesOpen, setCapabilitiesOpen] = useState(false);
  const [promptsOpen, setPromptsOpen] = useState(false);
  const [draftsOpen, setDraftsOpen] = useState(false);
  const [savedDrafts, setSavedDrafts] = useState<EmailDraft[]>([]);
  const [draftsLoading, setDraftsLoading] = useState(false);
  const [draftsError, setDraftsError] = useState<string | null>(null);
  const [timesheetsOpen, setTimesheetsOpen] = useState(false);
  const [savedTimesheets, setSavedTimesheets] = useState<TimesheetEntry[]>([]);
  const [timesheetSummary, setTimesheetSummary] = useState<TimesheetSummary | null>(null);
  const [timesheetsLoading, setTimesheetsLoading] = useState(false);
  const [timesheetsError, setTimesheetsError] = useState<string | null>(null);

  const loadDrafts = useCallback(async () => {
    if (!auth) return;
    setDraftsLoading(true);
    setDraftsError(null);
    try {
      const result = await listEmailDrafts();
      setSavedDrafts(result.data);
    } catch (err) {
      setDraftsError(err instanceof Error ? err.message : "Unable to load email drafts.");
    } finally {
      setDraftsLoading(false);
    }
  }, [auth]);

  const loadTimesheets = useCallback(async () => {
    if (!auth) return;
    setTimesheetsLoading(true);
    setTimesheetsError(null);
    try {
      const [listRes, summaryRes] = await Promise.all([
        listTimesheets(),
        getTimesheetSummary(),
      ]);
      setSavedTimesheets(listRes.data);
      setTimesheetSummary(summaryRes.data);
    } catch (err) {
      setTimesheetsError(err instanceof Error ? err.message : "Unable to load timesheets.");
    } finally {
      setTimesheetsLoading(false);
    }
  }, [auth]);

  useEffect(() => {
    void loadDrafts();
    void loadTimesheets();
  }, [loadDrafts, loadTimesheets, auth?.sessionId, state.turns.length]);

  return (
    <div className="app-shell">
      <HeaderBar
        health={state.health}
        hasTurns={state.turns.length > 0}
        isRequestInFlight={state.inFlight.active}
        capabilitiesOpen={capabilitiesOpen}
        capabilitiesCount={state.skills.items.length}
        draftsOpen={draftsOpen}
        draftsCount={savedDrafts.length}
        timesheetsOpen={timesheetsOpen}
        timesheetsCount={savedTimesheets.length}
        promptsOpen={promptsOpen}
        onToggleCapabilities={() => setCapabilitiesOpen((prev) => !prev)}
        onTogglePrompts={() => setPromptsOpen((prev) => !prev)}
        onToggleDrafts={
          auth
            ? () => {
                setDraftsOpen((prev) => {
                  const next = !prev;
                  if (next) void loadDrafts();
                  return next;
                });
              }
            : undefined
        }
        onToggleTimesheets={
          auth
            ? () => {
                setTimesheetsOpen((prev) => {
                  const next = !prev;
                  if (next) void loadTimesheets();
                  return next;
                });
              }
            : undefined
        }
        onRefresh={() => void refreshMetadata()}
        onClearSession={clearSession}
        auth={auth}
      />

      <div className="workspace-shell">
        <main className="chat-main">
          <ChatTimeline
            turns={state.turns}
            inFlight={state.inFlight}
            onOpenPrompts={() => setPromptsOpen(true)}
            onStopWaiting={stopWaiting}
            onRetryQuery={(query) => void submitQuery(query)}
            onPrefillDraft={setDraftQuery}
          />

          <ChatComposer
            draftQuery={state.draftQuery}
            validationError={state.composerValidationError}
            isRequestInFlight={state.inFlight.active}
            turnstileSiteKey={turnstileSiteKey}
            turnstileResetKey={turnstileResetKey}
            onTurnstileTokenChange={setTurnstileToken}
            onDraftChange={setDraftQuery}
            onSubmit={(query) => void submitQuery(query)}
            onStopWaiting={stopWaiting}
          />
        </main>

        {draftsOpen ? (
          <div
            className="drawer-backdrop"
            onClick={() => setDraftsOpen(false)}
          >
            <div
              className="drawer-panel"
              onClick={(e) => e.stopPropagation()}
            >
              <aside className="skills-sidebar" aria-label="Email drafts">
                <div className="drawer-header">
                  <h2>Email Drafts ({savedDrafts.length})</h2>
                  <button
                    type="button"
                    className="btn btn--sm btn--ghost"
                    onClick={() => setDraftsOpen(false)}
                  >
                    Close
                  </button>
                </div>
                <p className="header-subtitle">
                  Persisted for this anonymous demo session (mock delivery only).
                </p>
                <div className="drawer-actions">
                  <button
                    type="button"
                    className="btn btn--sm"
                    disabled={draftsLoading}
                    onClick={() => void loadDrafts()}
                  >
                    {draftsLoading ? "Refreshing…" : "Refresh drafts"}
                  </button>
                </div>
                {draftsError ? (
                  <p className="auth-error" role="alert">
                    {draftsError}
                  </p>
                ) : null}
                {savedDrafts.length === 0 && !draftsLoading ? (
                  <p className="header-subtitle">
                    No email drafts saved in this demo session yet.
                  </p>
                ) : (
                  savedDrafts.map((draft) => (
                    <EmailDraftCard key={`${draft.id}-v${draft.version}-${draft.status}`} initialDraft={draft} />
                  ))
                )}
              </aside>
            </div>
          </div>
        ) : null}

        {timesheetsOpen ? (
          <div
            className="drawer-backdrop"
            onClick={() => setTimesheetsOpen(false)}
          >
            <div
              className="drawer-panel"
              onClick={(e) => e.stopPropagation()}
            >
              <aside className="skills-sidebar" aria-label="Timesheets">
                <div className="drawer-header">
                  <h2>Timesheets ({savedTimesheets.length})</h2>
                  <button
                    type="button"
                    className="btn btn--sm btn--ghost"
                    onClick={() => setTimesheetsOpen(false)}
                  >
                    Close
                  </button>
                </div>
                <p className="header-subtitle">
                  Session-scoped synthetic timesheets with simulated manager approvals.
                </p>
                {timesheetSummary ? <TimesheetSummaryStrip summary={timesheetSummary} /> : null}
                <div className="drawer-actions">
                  <button
                    type="button"
                    className="btn btn--sm"
                    disabled={timesheetsLoading}
                    onClick={() => void loadTimesheets()}
                  >
                    {timesheetsLoading ? "Refreshing…" : "Refresh timesheets"}
                  </button>
                </div>
                {timesheetsError ? (
                  <p className="auth-error" role="alert">
                    {timesheetsError}
                  </p>
                ) : null}
                {savedTimesheets.length === 0 && !timesheetsLoading ? (
                  <p className="header-subtitle">
                    No session timesheets logged yet. Try asking the assistant to log hours!
                  </p>
                ) : (
                  savedTimesheets.map((entry) => (
                    <TimesheetEntryItem
                      key={`${entry.id}-v${entry.version}-${entry.approval_status}`}
                      initialEntry={entry}
                      onChanged={() => void loadTimesheets()}
                    />
                  ))
                )}
              </aside>
            </div>
          </div>
        ) : null}

        {promptsOpen ? (
          <div
            className="drawer-backdrop"
            onClick={() => setPromptsOpen(false)}
          >
            <div
              className="drawer-panel"
              onClick={(e) => e.stopPropagation()}
            >
              <QuickPromptsDrawer
                disabled={state.inFlight.active}
                onSelectPrompt={(query) => void submitQuery(query)}
                onOpenDrafts={
                  auth
                    ? () => {
                        setDraftsOpen(true);
                        void loadDrafts();
                      }
                    : undefined
                }
                onOpenTimesheets={
                  auth
                    ? () => {
                        setTimesheetsOpen(true);
                        void loadTimesheets();
                      }
                    : undefined
                }
                onClose={() => setPromptsOpen(false)}
              />
            </div>
          </div>
        ) : null}

        {capabilitiesOpen ? (
          <div
            className="drawer-backdrop"
            onClick={() => setCapabilitiesOpen(false)}
          >
            <div
              className="drawer-panel"
              onClick={(e) => e.stopPropagation()}
            >
              <SkillsSidebar
                skills={state.skills}
                onClose={() => setCapabilitiesOpen(false)}
              />
            </div>
          </div>
        ) : null}
      </div>
    </div>
  );
}

export interface AppProps {
  apiClient?: Partial<ChatApiClient>;
  coldStartRetryDelaysMs?: number[];
  turnstileSiteKey?: string;
  auth?: AuthSessionControls;
}

export function App({
  apiClient,
  coldStartRetryDelaysMs,
  turnstileSiteKey,
  auth,
}: AppProps = {}) {
  return (
    <ChatProvider
      apiClient={apiClient}
      coldStartRetryDelaysMs={coldStartRetryDelaysMs}
      turnstileSiteKey={turnstileSiteKey}
    >
      <ChatWorkspace auth={auth} />
    </ChatProvider>
  );
}
