import { useState } from "react";
import { ChatComposer } from "./components/ChatComposer";
import { ChatTimeline } from "./components/ChatTimeline";
import { HeaderBar } from "./components/HeaderBar";
import { SkillsSidebar } from "./components/SkillsSidebar";
import type { AuthSessionControls } from "./auth/Auth0Boundary";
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

  return (
    <div className="app-shell">
      <HeaderBar
        health={state.health}
        hasTurns={state.turns.length > 0}
        isRequestInFlight={state.inFlight.active}
        capabilitiesOpen={capabilitiesOpen}
        capabilitiesCount={state.skills.items.length}
        onToggleCapabilities={() => setCapabilitiesOpen((prev) => !prev)}
        onRefresh={() => void refreshMetadata()}
        onClearSession={clearSession}
        auth={auth}
      />

      <div className="workspace-shell">
        <main className="chat-main">
          <ChatTimeline
            turns={state.turns}
            inFlight={state.inFlight}
            onStarterSelect={(query) => void submitQuery(query)}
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
