import { ChatComposer } from "./components/ChatComposer";
import { ChatTimeline } from "./components/ChatTimeline";
import { HeaderBar } from "./components/HeaderBar";
import { SkillsSidebar } from "./components/SkillsSidebar";
import {
  ChatProvider,
  useChatContext,
  type ChatApiClient,
} from "./state/chatContext";

function ChatWorkspace() {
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

  return (
    <div className="app-shell">
      <HeaderBar
        health={state.health}
        hasTurns={state.turns.length > 0}
        isRequestInFlight={state.inFlight.active}
        onRefresh={() => void refreshMetadata()}
        onClearSession={clearSession}
      />

      <div className="workspace-grid">
        <SkillsSidebar skills={state.skills} />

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
      </div>
    </div>
  );
}

export interface AppProps {
  apiClient?: Partial<ChatApiClient>;
  coldStartRetryDelaysMs?: number[];
  turnstileSiteKey?: string;
}

export function App({
  apiClient,
  coldStartRetryDelaysMs,
  turnstileSiteKey,
}: AppProps = {}) {
  return (
    <ChatProvider
      apiClient={apiClient}
      coldStartRetryDelaysMs={coldStartRetryDelaysMs}
      turnstileSiteKey={turnstileSiteKey}
    >
      <ChatWorkspace />
    </ChatProvider>
  );
}
