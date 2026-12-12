import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useReducer,
  useRef,
  useState,
  type ReactNode,
} from "react";
import {
  fetchHealth,
  fetchPublicSkillSummaries,
  resetConversationContext,
  sendChatQuery,
} from "../api/agentApi";
import { ApiClientError, type ApiRequestOptions } from "../api/client";
import type { AgentChatResponse, HealthResponse } from "../schemas/apiSchemas";
import type { ApiErrorCode, ChatTurn, PublicSkillSummary } from "../types/chat";
import { validateAndNormalizeQuery } from "../utils/queryValidation";
import { createSafeRequestId } from "../utils/requestId";

export const DEFAULT_COLD_START_RETRY_DELAYS_MS = [5000, 10000, 15000, 20000, 20000, 20000];

export interface HealthState {
  status: "loading" | "ready" | "error";
  data: HealthResponse | null;
  errorMessage: string | null;
  retryingColdStart: boolean;
  coldStartAttempt: number;
  coldStartMaxAttempts: number;
}

export interface SkillsState {
  status: "loading" | "ready" | "error";
  items: PublicSkillSummary[];
  errorMessage: string | null;
}

export interface ChatState {
  health: HealthState;
  skills: SkillsState;
  turns: ChatTurn[];
  draftQuery: string;
  composerValidationError: string | null;
  inFlight: {
    active: boolean;
    activeRequestId: string | null;
  };
}

type ChatAction =
  | { type: "HEALTH_LOADING" }
  | { type: "HEALTH_SUCCESS"; payload: HealthResponse }
  | {
      type: "HEALTH_ERROR";
      message: string;
      retryingColdStart: boolean;
      coldStartAttempt: number;
      coldStartMaxAttempts: number;
    }
  | { type: "SKILLS_LOADING" }
  | { type: "SKILLS_SUCCESS"; payload: PublicSkillSummary[] }
  | { type: "SKILLS_ERROR"; message: string }
  | { type: "SET_DRAFT_QUERY"; query: string }
  | { type: "SET_COMPOSER_VALIDATION_ERROR"; error: string | null }
  | { type: "REQUEST_STARTED"; userTurn: Extract<ChatTurn, { role: "user" }> }
  | { type: "REQUEST_SUCCEEDED"; assistantTurn: Extract<ChatTurn, { role: "assistant" }> }
  | { type: "REQUEST_FAILED"; errorTurn: Extract<ChatTurn, { role: "assistant_error" }> }
  | { type: "CLEAR_SESSION" };

export const initialChatState: ChatState = {
  health: {
    status: "loading",
    data: null,
    errorMessage: null,
    retryingColdStart: false,
    coldStartAttempt: 0,
    coldStartMaxAttempts: 0,
  },
  skills: { status: "loading", items: [], errorMessage: null },
  turns: [],
  draftQuery: "",
  composerValidationError: null,
  inFlight: { active: false, activeRequestId: null },
};

export function chatReducer(state: ChatState, action: ChatAction): ChatState {
  switch (action.type) {
    case "HEALTH_LOADING":
      return {
        ...state,
        health: {
          ...state.health,
          status: "loading",
          errorMessage: null,
          retryingColdStart: false,
        },
      };
    case "HEALTH_SUCCESS":
      return {
        ...state,
        health: {
          status: "ready",
          data: action.payload,
          errorMessage: null,
          retryingColdStart: false,
          coldStartAttempt: 0,
          coldStartMaxAttempts: 0,
        },
      };
    case "HEALTH_ERROR":
      return {
        ...state,
        health: {
          status: "error",
          data: null,
          errorMessage: action.message,
          retryingColdStart: action.retryingColdStart,
          coldStartAttempt: action.coldStartAttempt,
          coldStartMaxAttempts: action.coldStartMaxAttempts,
        },
      };
    case "SKILLS_LOADING":
      return {
        ...state,
        skills: { ...state.skills, status: "loading", errorMessage: null },
      };
    case "SKILLS_SUCCESS":
      return {
        ...state,
        skills: { status: "ready", items: action.payload, errorMessage: null },
      };
    case "SKILLS_ERROR":
      return {
        ...state,
        skills: { status: "error", items: [], errorMessage: action.message },
      };
    case "SET_DRAFT_QUERY": {
      const shouldClearError =
        state.composerValidationError !== null &&
        validateAndNormalizeQuery(action.query).ok;
      return {
        ...state,
        draftQuery: action.query,
        composerValidationError: shouldClearError
          ? null
          : state.composerValidationError,
      };
    }
    case "SET_COMPOSER_VALIDATION_ERROR":
      return {
        ...state,
        composerValidationError: action.error,
      };
    case "REQUEST_STARTED":
      return {
        ...state,
        turns: [...state.turns, action.userTurn],
        draftQuery: "",
        composerValidationError: null,
        inFlight: {
          active: true,
          activeRequestId: action.userTurn.clientRequestId,
        },
      };
    case "REQUEST_SUCCEEDED":
      return {
        ...state,
        turns: [...state.turns, action.assistantTurn],
        inFlight: { active: false, activeRequestId: null },
      };
    case "REQUEST_FAILED":
      return {
        ...state,
        turns: [...state.turns, action.errorTurn],
        inFlight: { active: false, activeRequestId: null },
      };
    case "CLEAR_SESSION":
      return {
        ...state,
        turns: [],
        draftQuery: "",
        composerValidationError: null,
      };
  }
}

export interface ChatApiClient {
  fetchHealth: (
    options?: ApiRequestOptions,
  ) => Promise<{ data: HealthResponse; requestId: string }>;
  fetchPublicSkillSummaries: (
    options?: ApiRequestOptions,
  ) => Promise<{ data: PublicSkillSummary[]; requestId: string }>;
  sendChatQuery: (
    rawQuery: string,
    options?: ApiRequestOptions,
  ) => Promise<{ data: AgentChatResponse; requestId: string }>;
}

const defaultApiClient: ChatApiClient = {
  fetchHealth,
  fetchPublicSkillSummaries,
  sendChatQuery,
};

export interface ChatContextValue {
  state: ChatState;
  turnstileSiteKey: string;
  turnstileResetKey: number;
  setTurnstileToken: (token: string | null) => void;
  setDraftQuery: (query: string) => void;
  submitQuery: (rawQuery: string) => Promise<void>;
  stopWaiting: () => void;
  clearSession: () => void;
  refreshMetadata: () => Promise<void>;
}

const ChatContext = createContext<ChatContextValue | null>(null);

function makeTurnId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `turn-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
}

export interface ChatProviderProps {
  children: ReactNode;
  apiClient?: Partial<ChatApiClient>;
  coldStartRetryDelaysMs?: number[];
  turnstileSiteKey?: string;
}

const CHAT_TURNS_STORAGE_KEY = "intent_mcp_chat_turns_v1";

function loadPersistedTurns(): ChatTurn[] {
  if (typeof window === "undefined" || !window.sessionStorage) return [];
  try {
    const raw = window.sessionStorage.getItem(CHAT_TURNS_STORAGE_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed) ? (parsed as ChatTurn[]) : [];
  } catch {
    return [];
  }
}

export function ChatProvider({
  children,
  apiClient,
  coldStartRetryDelaysMs,
  turnstileSiteKey,
}: ChatProviderProps) {
  const [state, dispatch] = useReducer(
    chatReducer,
    initialChatState,
    (base) => (apiClient ? base : { ...base, turns: loadPersistedTurns() }),
  );
  const [turnstileToken, setTurnstileToken] = useState<string | null>(null);
  const [turnstileResetKey, setTurnstileResetKey] = useState(0);

  useEffect(() => {
    if (apiClient || typeof window === "undefined" || !window.sessionStorage) return;
    try {
      window.sessionStorage.setItem(
        CHAT_TURNS_STORAGE_KEY,
        JSON.stringify(state.turns.slice(-30)),
      );
    } catch {
      // Ignore storage quota errors cleanly.
    }
  }, [apiClient, state.turns]);

  const resolvedTurnstileSiteKey = (
    turnstileSiteKey ??
    import.meta.env.VITE_TURNSTILE_SITE_KEY ??
    ""
  ).trim();

  const retryDelays = useMemo(
    () =>
      coldStartRetryDelaysMs ??
      (apiClient ? [] : DEFAULT_COLD_START_RETRY_DELAYS_MS),
    [apiClient, coldStartRetryDelaysMs],
  );

  const resolvedApi = useMemo<ChatApiClient>(
    () => ({
      fetchHealth: apiClient?.fetchHealth ?? defaultApiClient.fetchHealth,
      fetchPublicSkillSummaries:
        apiClient?.fetchPublicSkillSummaries ??
        defaultApiClient.fetchPublicSkillSummaries,
      sendChatQuery: apiClient?.sendChatQuery ?? defaultApiClient.sendChatQuery,
    }),
    [apiClient],
  );

  const abortControllerRef = useRef<AbortController | null>(null);
  const retryTimerRef = useRef<number | null>(null);
  const isSubmittingRef = useRef(false);

  const clearRetryTimer = useCallback(() => {
    if (retryTimerRef.current !== null) {
      window.clearTimeout(retryTimerRef.current);
      retryTimerRef.current = null;
    }
  }, []);

  const loadMetadataAttempt = useCallback(
    async (attemptIndex: number) => {
      clearRetryTimer();
      dispatch({ type: "HEALTH_LOADING" });
      dispatch({ type: "SKILLS_LOADING" });

      const [healthResult, skillsResult] = await Promise.allSettled([
        resolvedApi.fetchHealth(),
        resolvedApi.fetchPublicSkillSummaries(),
      ]);

      if (healthResult.status === "fulfilled") {
        dispatch({ type: "HEALTH_SUCCESS", payload: healthResult.value.data });
      } else {
        const msg =
          healthResult.reason instanceof Error
            ? healthResult.reason.message
            : "Health check failed.";
        const hasMoreRetries = attemptIndex < retryDelays.length;
        const nextDelaySec = hasMoreRetries
          ? Math.max(1, Math.round((retryDelays[attemptIndex] ?? 5000) / 1000))
          : 0;
        const wakingMessage = hasMoreRetries
          ? `Backend waking from cold start (retry ${attemptIndex + 1}/${retryDelays.length} in ${nextDelaySec}s)...`
          : retryDelays.length > 0
            ? "Backend did not respond after ~90s of cold-start retries. Click Retry connection to try again."
            : msg;
        dispatch({
          type: "HEALTH_ERROR",
          message: wakingMessage,
          retryingColdStart: hasMoreRetries,
          coldStartAttempt: attemptIndex,
          coldStartMaxAttempts: retryDelays.length,
        });
        if (hasMoreRetries) {
          const delayMs = retryDelays[attemptIndex] ?? 5000;
          retryTimerRef.current = window.setTimeout(() => {
            void loadMetadataAttempt(attemptIndex + 1);
          }, delayMs);
        }
      }

      if (skillsResult.status === "fulfilled") {
        dispatch({ type: "SKILLS_SUCCESS", payload: skillsResult.value.data });
      } else {
        const msg =
          skillsResult.reason instanceof Error
            ? skillsResult.reason.message
            : "Unable to load available skills.";
        dispatch({ type: "SKILLS_ERROR", message: msg });
      }
    },
    [clearRetryTimer, resolvedApi, retryDelays],
  );

  const refreshMetadata = useCallback(async () => {
    await loadMetadataAttempt(0);
  }, [loadMetadataAttempt]);

  useEffect(() => {
    void loadMetadataAttempt(0);
    return () => {
      clearRetryTimer();
      abortControllerRef.current?.abort();
    };
  }, [clearRetryTimer, loadMetadataAttempt]);

  const setDraftQuery = useCallback((query: string) => {
    dispatch({ type: "SET_DRAFT_QUERY", query });
  }, []);

  const handleTurnstileTokenChange = useCallback((token: string | null) => {
    setTurnstileToken(token);
    if (token) {
      dispatch({ type: "SET_COMPOSER_VALIDATION_ERROR", error: null });
    }
  }, []);

  const stopWaiting = useCallback(() => {
    abortControllerRef.current?.abort();
  }, []);

  const clearSession = useCallback(() => {
    abortControllerRef.current?.abort();
    dispatch({ type: "CLEAR_SESSION" });
    if (!apiClient) {
      try {
        window.sessionStorage?.removeItem(CHAT_TURNS_STORAGE_KEY);
      } catch {
        // Ignore storage errors cleanly.
      }
      void resetConversationContext().catch(() => undefined);
    }
  }, [apiClient]);

  const submitQuery = useCallback(
    async (rawQuery: string) => {
      if (
        isSubmittingRef.current ||
        state.inFlight.active ||
        abortControllerRef.current !== null
      ) {
        return;
      }

      const validation = validateAndNormalizeQuery(rawQuery);
      if (!validation.ok) {
        dispatch({ type: "SET_COMPOSER_VALIDATION_ERROR", error: validation.error });
        return;
      }

      let effectiveQuery = validation.normalizedQuery;
      const lastTurn = state.turns[state.turns.length - 1];
      const prevUserTurn = state.turns[state.turns.length - 2];
      const startsNewCommand = /^(show|list|get|find|search|compare|generate|create|draft|write|send|what|who|which|how)\b/i.test(
        effectiveQuery,
      );
      if (
        lastTurn?.role === "assistant" &&
        lastTurn.response.status === "clarification_required" &&
        prevUserTurn?.role === "user" &&
        (effectiveQuery.includes("@") || (!startsNewCommand && effectiveQuery.length <= 80))
      ) {
        effectiveQuery = `${prevUserTurn.query} (${effectiveQuery})`.slice(0, 4000);
      }

      if (resolvedTurnstileSiteKey && !turnstileToken) {
        dispatch({
          type: "SET_COMPOSER_VALIDATION_ERROR",
          error: "Please complete the human verification challenge before sending.",
        });
        return;
      }

      isSubmittingRef.current = true;
      const clientRequestId = createSafeRequestId();
      const userTurn: Extract<ChatTurn, { role: "user" }> = {
        id: makeTurnId(),
        role: "user",
        query: validation.normalizedQuery,
        createdAt: new Date().toISOString(),
        clientRequestId,
      };

      const controller = new AbortController();
      abortControllerRef.current = controller;
      dispatch({ type: "REQUEST_STARTED", userTurn });

      try {
        const requestOptions: ApiRequestOptions = {
          signal: controller.signal,
          requestId: clientRequestId,
        };
        if (resolvedTurnstileSiteKey && turnstileToken) {
          requestOptions.turnstileToken = turnstileToken;
        }
        const { data, requestId } = await resolvedApi.sendChatQuery(
          effectiveQuery,
          requestOptions,
        );

        dispatch({
          type: "REQUEST_SUCCEEDED",
          assistantTurn: {
            id: makeTurnId(),
            role: "assistant",
            createdAt: new Date().toISOString(),
            requestId,
            response: data,
          },
        });
      } catch (err: unknown) {
        let code: ApiErrorCode = "NETWORK_ERROR";
        let httpStatus: number | null = null;
        let message = "Unable to complete request.";

        if (err instanceof ApiClientError) {
          code = err.code;
          httpStatus = err.httpStatus;
          message = err.message;
        } else if (err instanceof Error) {
          message = err.message;
        }

        dispatch({
          type: "REQUEST_FAILED",
          errorTurn: {
            id: makeTurnId(),
            role: "assistant_error",
            createdAt: new Date().toISOString(),
            failedQuery: validation.normalizedQuery,
            code,
            httpStatus,
            message,
          },
        });
      } finally {
        isSubmittingRef.current = false;
        if (abortControllerRef.current === controller) {
          abortControllerRef.current = null;
        }
        if (resolvedTurnstileSiteKey) {
          setTurnstileResetKey((prev) => prev + 1);
        }
      }
    },
    [resolvedApi, resolvedTurnstileSiteKey, state.inFlight.active, turnstileToken],
  );

  const value = useMemo<ChatContextValue>(
    () => ({
      state,
      turnstileSiteKey: resolvedTurnstileSiteKey,
      turnstileResetKey,
      setTurnstileToken: handleTurnstileTokenChange,
      setDraftQuery,
      submitQuery,
      stopWaiting,
      clearSession,
      refreshMetadata,
    }),
    [
      state,
      resolvedTurnstileSiteKey,
      turnstileResetKey,
      handleTurnstileTokenChange,
      setDraftQuery,
      submitQuery,
      stopWaiting,
      clearSession,
      refreshMetadata,
    ],
  );

  return <ChatContext.Provider value={value}>{children}</ChatContext.Provider>;
}

export function useChatContext(): ChatContextValue {
  const ctx = useContext(ChatContext);
  if (!ctx) {
    throw new Error("useChatContext must be used inside a ChatProvider.");
  }
  return ctx;
}
