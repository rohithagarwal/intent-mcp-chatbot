"""Stage 7B-1 tests: Gemini embeddings, 2000-token count_tokens safety gate, MRL L2 norm, and guardrails sanitization."""

from __future__ import annotations

import asyncio
import math
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from google.genai import errors as genai_errors
from pydantic import ValidationError

from app.agent.orchestrator import SkillBasedAgent
from app.config import EMBEDDING_DIMENSIONS, EMBEDDING_MAX_INPUT_TOKENS, Settings
from app.guardrails import (
    GuardrailConfigurationError,
    GuardrailEmbeddingBlockedError,
    create_guardrails_service,
)
from app.intent.schemas import IntentDetectionResult, IntentEntities, IntentName
from app.llm.base import BaseLLMProvider
from app.llm.exceptions import (
    LLMAuthenticationError,
    LLMConfigurationError,
    LLMInputLimitError,
    LLMMalformedResponseError,
    LLMRateLimitError,
)
from app.llm.providers.gemini import GeminiProvider
from app.llm.schemas import EmbeddingRequest, LLMMessage, LLMRequest, LLMResponse
from app.retrieval.query_embedder import DocumentQueryEmbedder
from app.services.intent_service import IntentDetectionExecution
from app.services.llm_service import LLMService
from app.skills.base import BaseSkill
from app.skills.registry import SkillRegistry
from app.skills.schemas import (
    DocumentSkillInput,
    DocumentSkillOutput,
    ExecutionContext,
    SkillOperationSpec,
    SkillResult,
)


def _make_settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "_env_file": None,
        "app_env": "development",
        "gemini_api_key": "AIzaSyFakeUnitTestKey1234567890",
        "llm_max_retries": 2,
        "llm_retry_base_delay_seconds": 0.0,
        "llm_retry_max_delay_seconds": 0.0,
        "embedding_batch_size": 32,
    }
    defaults.update(overrides)
    return Settings(**defaults)


def _make_raw_vector(seed: float = 1.0, dim: int = EMBEDDING_DIMENSIONS) -> list[float]:
    return [seed + (i % 7) * 0.25 for i in range(dim)]


class _FakeAsyncModels:
    """Fake google-genai AsyncModels recording every count_tokens and embed_content call."""

    def __init__(
        self,
        *,
        token_counter: Any = None,
        embedder: Any = None,
    ) -> None:
        self.count_tokens_calls: list[dict[str, Any]] = []
        self.embed_content_calls: list[dict[str, Any]] = []
        self._token_counter = token_counter
        self._embedder = embedder

    async def count_tokens(self, *, model: str, contents: Any, config: Any = None) -> Any:
        self.count_tokens_calls.append({"model": model, "contents": contents, "config": config})
        if self._token_counter is not None:
            result = self._token_counter(model, contents)
            if isinstance(result, Exception):
                raise result
            return result
        return SimpleNamespace(total_tokens=16)

    async def embed_content(self, *, model: str, contents: Any, config: Any = None) -> Any:
        self.embed_content_calls.append({"model": model, "contents": contents, "config": config})
        if self._embedder is not None:
            result = self._embedder(model, contents, config)
            if isinstance(result, Exception):
                raise result
            return result
        texts = list(contents) if isinstance(contents, list) else [contents]
        return SimpleNamespace(
            embeddings=[
                SimpleNamespace(values=_make_raw_vector(seed=float(idx + 1)))
                for idx, _ in enumerate(texts)
            ]
        )


def _make_fake_client(fake_models: _FakeAsyncModels) -> Any:
    return SimpleNamespace(aio=SimpleNamespace(models=fake_models))


class TestEmbeddingConfigAndContracts:
    def test_fixed_dimensions_and_2000_token_limit_enforced_across_settings_and_schema(self) -> None:
        settings = _make_settings()
        assert settings.embedding_model == "gemini-embedding-001"
        assert settings.embedding_dimensions == EMBEDDING_DIMENSIONS == 1536
        assert settings.embedding_max_input_tokens == EMBEDDING_MAX_INPUT_TOKENS == 2000

        with pytest.raises(ValidationError):
            _make_settings(embedding_dimensions=768)
        with pytest.raises(ValidationError):
            _make_settings(embedding_dimensions=3072)
        with pytest.raises(ValidationError):
            _make_settings(embedding_max_input_tokens=2048)

        with pytest.raises(ValidationError):
            EmbeddingRequest(texts=["valid text"], output_dimensionality=768)  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            EmbeddingRequest(texts=["valid text"], max_input_tokens=2048)  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            EmbeddingRequest(texts=["   "])

    def test_base_llm_provider_default_embed_texts_keeps_legacy_subclasses_compatible(self) -> None:
        class _LegacyGenerateOnlyProvider(BaseLLMProvider):
            @property
            def provider_name(self) -> str:
                return "legacy"

            async def generate(self, request: LLMRequest) -> LLMResponse:
                del request
                return LLMResponse(content="ok", provider="legacy", model="stub")

        provider = _LegacyGenerateOnlyProvider()
        with pytest.raises(LLMConfigurationError, match="does not support text embeddings"):
            asyncio.run(provider.embed_texts(EmbeddingRequest(texts=["hello"])))


class TestGeminiProviderEmbeddingsAndTokenGate:
    def test_embed_texts_uses_existing_client_no_auto_truncate_and_normalizes_l2(self) -> None:
        fake_models = _FakeAsyncModels()
        provider = GeminiProvider(_make_settings(), client=_make_fake_client(fake_models))

        res = asyncio.run(
            provider.embed_texts(
                EmbeddingRequest(
                    texts=["Leave policy allows 18 days.", "Project allocation cap is 2."],
                    task_type="RETRIEVAL_DOCUMENT",
                    title="Leave_Policy.pdf",
                )
            )
        )

        assert len(fake_models.count_tokens_calls) == 2
        assert len(fake_models.embed_content_calls) == 1
        call = fake_models.embed_content_calls[0]
        assert call["model"] == "gemini-embedding-001"
        cfg_dump = call["config"].model_dump()
        assert cfg_dump["task_type"] == "RETRIEVAL_DOCUMENT"
        assert cfg_dump["output_dimensionality"] == 1536
        assert cfg_dump["title"] == "Leave_Policy.pdf"
        assert cfg_dump.get("auto_truncate") is None

        assert res.dimensions == 1536
        assert len(res.embeddings) == 2
        for vec in res.embeddings:
            assert len(vec) == 1536
            norm = math.sqrt(sum(v * v for v in vec))
            assert math.isclose(norm, 1.0, rel_tol=1e-6)

    def test_boundary_2000_tokens_accepted_and_2001_tokens_rejected_before_embed(self) -> None:
        fake_ok = _FakeAsyncModels(
            token_counter=lambda _model, _text: SimpleNamespace(total_tokens=2000)
        )
        provider_ok = GeminiProvider(_make_settings(), client=_make_fake_client(fake_ok))
        ok_res = asyncio.run(
            provider_ok.embed_texts(
                EmbeddingRequest(texts=["Exactly 2000 tokens text."], task_type="RETRIEVAL_QUERY")
            )
        )
        assert len(ok_res.embeddings) == 1
        assert len(fake_ok.count_tokens_calls) == 1
        assert len(fake_ok.embed_content_calls) == 1

        fake_over = _FakeAsyncModels(
            token_counter=lambda _model, _text: SimpleNamespace(total_tokens=2001)
        )
        provider_over = GeminiProvider(_make_settings(), client=_make_fake_client(fake_over))
        with pytest.raises(LLMInputLimitError, match="2001 tokens") as exc_info:
            asyncio.run(
                provider_over.embed_texts(
                    EmbeddingRequest(texts=["One token too many."], task_type="RETRIEVAL_QUERY")
                )
            )
        assert exc_info.value.token_count == 2001
        assert exc_info.value.max_tokens == 2000
        assert exc_info.value.retryable is False
        assert len(fake_over.count_tokens_calls) == 1
        assert len(fake_over.embed_content_calls) == 0

    @pytest.mark.parametrize(
        "label,payload,reported_tokens",
        [
            ("ordinary_prose", "Normal English prose explaining policy rules. " * 40, 2005),
            ("dense_numeric", "9876543210,1234567890;" * 120, 2010),
            (
                "long_identifiers",
                " ".join(f"CHK-{i:032X}" for i in range(120)),
                2040,
            ),
            (
                "non_ascii_text",
                "\u65e5\u672c\u8a9e\u30c6\u30ad\u30b9\u30c8\u00e9\u00f1\u2605" * 180,
                2055,
            ),
        ],
    )
    def test_rejects_oversized_diverse_inputs_without_truncation_or_embed_call(
        self,
        label: str,
        payload: str,
        reported_tokens: int,
    ) -> None:
        del label
        fake_models = _FakeAsyncModels(
            token_counter=lambda _model, _text: SimpleNamespace(total_tokens=reported_tokens)
        )
        provider = GeminiProvider(_make_settings(), client=_make_fake_client(fake_models))
        with pytest.raises(LLMInputLimitError):
            asyncio.run(
                provider.embed_texts(
                    EmbeddingRequest(texts=[payload], task_type="RETRIEVAL_DOCUMENT")
                )
            )
        assert len(fake_models.count_tokens_calls) == 1
        assert len(fake_models.embed_content_calls) == 0

    def test_count_tokens_failures_fail_closed_with_zero_embed_calls(self) -> None:
        fake_none = _FakeAsyncModels(
            token_counter=lambda _model, _text: SimpleNamespace(total_tokens=None)
        )
        provider_none = GeminiProvider(_make_settings(), client=_make_fake_client(fake_none))
        with pytest.raises(LLMMalformedResponseError, match="count_tokens"):
            asyncio.run(provider_none.embed_texts(EmbeddingRequest(texts=["Valid text"])))
        assert len(fake_none.embed_content_calls) == 0

        fake_err = _FakeAsyncModels(
            token_counter=lambda _model, _text: httpx.ConnectError("token service unreachable")
        )
        provider_err = GeminiProvider(_make_settings(), client=_make_fake_client(fake_err))
        with pytest.raises(Exception):
            asyncio.run(provider_err.embed_texts(EmbeddingRequest(texts=["Valid text"])))
        assert len(fake_err.embed_content_calls) == 0

    def test_rejects_malformed_vectors_wrong_dim_count_zero_norm_and_non_finite(self) -> None:
        wrong_dim = _FakeAsyncModels(
            embedder=lambda _m, _c, _cfg: SimpleNamespace(
                embeddings=[SimpleNamespace(values=[1.0] * 768)]
            )
        )
        with pytest.raises(LLMMalformedResponseError, match="1536-dimensional"):
            asyncio.run(
                GeminiProvider(_make_settings(), client=_make_fake_client(wrong_dim)).embed_texts(
                    EmbeddingRequest(texts=["one"])
                )
            )

        zero_norm = _FakeAsyncModels(
            embedder=lambda _m, _c, _cfg: SimpleNamespace(
                embeddings=[SimpleNamespace(values=[0.0] * 1536)]
            )
        )
        with pytest.raises(LLMMalformedResponseError, match="zero norm"):
            asyncio.run(
                GeminiProvider(_make_settings(), client=_make_fake_client(zero_norm)).embed_texts(
                    EmbeddingRequest(texts=["one"])
                )
            )

        nan_vec = _FakeAsyncModels(
            embedder=lambda _m, _c, _cfg: SimpleNamespace(
                embeddings=[SimpleNamespace(values=[float("nan")] + [1.0] * 1535)]
            )
        )
        with pytest.raises(LLMMalformedResponseError, match="non-finite"):
            asyncio.run(
                GeminiProvider(_make_settings(), client=_make_fake_client(nan_vec)).embed_texts(
                    EmbeddingRequest(texts=["one"])
                )
            )


class TestLLMServiceEmbeddingsBatchingAndRetries:
    def test_multi_batch_preflight_rejects_later_oversized_chunk_before_any_embed_call(self) -> None:
        def _token_counter(_model: str, contents: str) -> Any:
            if "CHUNK-4" in contents:
                return SimpleNamespace(total_tokens=2001)
            return SimpleNamespace(total_tokens=120)

        fake_models = _FakeAsyncModels(token_counter=_token_counter)
        settings = _make_settings(embedding_batch_size=2)
        service = LLMService(
            GeminiProvider(settings, client=_make_fake_client(fake_models)),
            settings,
        )
        with pytest.raises(LLMInputLimitError, match="index 3"):
            asyncio.run(
                service.embed_texts(
                    ["CHUNK-1", "CHUNK-2", "CHUNK-3", "CHUNK-4", "CHUNK-5"],
                    task_type="RETRIEVAL_DOCUMENT",
                    title="Handbook.pdf",
                )
            )
        # All chunks token-checked upfront before batch 1; 0 embed_content calls executed.
        assert len(fake_models.count_tokens_calls) == 4
        assert len(fake_models.embed_content_calls) == 0

    def test_multi_batch_execution_and_transient_retry_recovery(self) -> None:
        state = {"count_calls": 0, "embed_calls": 0}

        def _token_counter(_model: str, _contents: str) -> Any:
            state["count_calls"] += 1
            if state["count_calls"] == 1:
                raise genai_errors.ServerError(503, {"error": {"message": "transient"}}, None)
            return SimpleNamespace(total_tokens=250)

        def _embedder(_model: str, contents: list[str], _config: Any) -> Any:
            state["embed_calls"] += 1
            if state["embed_calls"] == 1:
                raise genai_errors.ClientError(429, {"error": {"message": "rate limit"}}, None)
            return SimpleNamespace(
                embeddings=[
                    SimpleNamespace(values=_make_raw_vector(seed=float(idx + 1)))
                    for idx, _ in enumerate(contents)
                ]
            )

        fake_models = _FakeAsyncModels(token_counter=_token_counter, embedder=_embedder)
        settings = _make_settings(embedding_batch_size=2, llm_max_retries=2)
        service = LLMService(
            GeminiProvider(settings, client=_make_fake_client(fake_models)),
            settings,
        )
        res = asyncio.run(
            service.embed_texts(
                ["chunk one", "chunk two", "chunk three"],
                task_type="RETRIEVAL_DOCUMENT",
                title="Guide.pdf",
            )
        )
        assert len(res.embeddings) == 3
        assert len(fake_models.embed_content_calls) == 3  # 1 retry + 2 batches
        assert res.dimensions == 1536

    def test_auth_error_not_retried(self) -> None:
        fake_models = _FakeAsyncModels(
            token_counter=lambda _m, _c: genai_errors.ClientError(
                401, {"error": {"message": "bad key"}}, None
            )
        )
        settings = _make_settings(llm_max_retries=3)
        service = LLMService(
            GeminiProvider(settings, client=_make_fake_client(fake_models)),
            settings,
        )
        with pytest.raises(LLMAuthenticationError):
            asyncio.run(service.embed_texts(["hello world"]))
        assert len(fake_models.count_tokens_calls) == 1
        assert len(fake_models.embed_content_calls) == 0


class TestPreEmbeddingGuardrailsSanitization:
    def test_query_embedder_requires_guardrails_instance(self) -> None:
        settings = _make_settings()
        service = LLMService(
            GeminiProvider(settings, client=_make_fake_client(_FakeAsyncModels())),
            settings,
        )
        with pytest.raises(GuardrailConfigurationError):
            DocumentQueryEmbedder(llm_service=service, guardrails=None)

    def test_model_produced_pii_in_search_query_and_policy_topic_is_redacted_before_embedding(
        self,
    ) -> None:
        fake_models = _FakeAsyncModels()
        settings = _make_settings(app_env="development", guardrails_expose_synthetic_demo_in_dev=True)
        guardrails = create_guardrails_service(settings)
        service = LLMService(
            GeminiProvider(settings, client=_make_fake_client(fake_models)),
            settings,
        )
        embedder = DocumentQueryEmbedder(llm_service=service, guardrails=guardrails)

        embedded = asyncio.run(
            embedder.embed_query(
                search_query=(
                    "Check leave balance for rohit.sharma@synthetic-demo.local "
                    "and personal jane@example.com SSN 123-45-6789"
                ),
                policy_topic="benefits contact +1-555-234-5678",
                context=ExecutionContext(request_id="req-pii-embed"),
            )
        )

        assert "rohit.sharma@synthetic-demo.local" not in embedded.embedded_text
        assert "jane@example.com" not in embedded.embedded_text
        assert "123-45-6789" not in embedded.embedded_text
        assert "555-234-5678" not in embedded.embedded_text
        assert "[REDACTED_EMAIL]" in embedded.embedded_text
        assert "[REDACTED_SSN]" in embedded.embedded_text
        assert "[REDACTED_PHONE]" in embedded.embedded_text

        sent_to_count = fake_models.count_tokens_calls[0]["contents"]
        sent_to_embed = fake_models.embed_content_calls[0]["contents"][0]
        for raw_pii in (
            "rohit.sharma@synthetic-demo.local",
            "jane@example.com",
            "123-45-6789",
            "555-234-5678",
        ):
            assert raw_pii not in sent_to_count
            assert raw_pii not in sent_to_embed

    @pytest.mark.parametrize(
        "search_query,policy_topic",
        [
            ("leave rules with AIzaSyRealLookingFakeSecret1234567890abcd", None),
            (None, "policy postgresql://admin:SuperSecretPass123@db.neon.tech/neondb"),
            ("check token sk-\u200bproj-\u200bABCDEFGH1234567890", "security"),
            ("use configured key FakeUnitTestKey123456", None),
        ],
    )
    def test_detected_secrets_in_search_query_or_topic_never_reach_count_or_embed_api(
        self,
        search_query: str | None,
        policy_topic: str | None,
    ) -> None:
        fake_models = _FakeAsyncModels()
        settings = _make_settings(gemini_api_key="AIzaSyConfiguredFakeUnitTestKey12345678")
        guardrails = create_guardrails_service(settings)
        service = LLMService(
            GeminiProvider(settings, client=_make_fake_client(fake_models)),
            settings,
        )
        embedder = DocumentQueryEmbedder(llm_service=service, guardrails=guardrails)

        with pytest.raises(GuardrailEmbeddingBlockedError):
            asyncio.run(
                embedder.embed_query(
                    search_query=search_query,
                    policy_topic=policy_topic,
                    context=ExecutionContext(request_id="req-secret-embed"),
                )
            )
        assert len(fake_models.count_tokens_calls) == 0
        assert len(fake_models.embed_content_calls) == 0

    def test_skill_based_agent_sanitizes_model_produced_document_entities_before_skill_runs(
        self,
    ) -> None:
        fake_models = _FakeAsyncModels()
        settings = _make_settings()
        guardrails = create_guardrails_service(settings)
        llm_service = LLMService(
            GeminiProvider(settings, client=_make_fake_client(fake_models)),
            settings,
        )
        embedder = DocumentQueryEmbedder(llm_service=llm_service, guardrails=guardrails)
        observed_inputs: list[tuple[str | None, str | None]] = []

        class _EmbeddingDocumentSkill(BaseSkill):
            _OPS = {
                IntentName.SEARCH_DOCUMENTS: SkillOperationSpec(
                    operation="search_documents",
                    entity_arg_map={
                        "policy_topic": "policy_topic",
                        "search_query": "search_query",
                    },
                    query_fallback_arg="search_query",
                )
            }

            @property
            def name(self) -> str:
                return "document"

            @property
            def description(self) -> str:
                return "Test embedding document skill"

            @property
            def supported_intents(self) -> tuple[IntentName, ...]:
                return (IntentName.SEARCH_DOCUMENTS,)

            @property
            def operations(self) -> dict[IntentName, SkillOperationSpec]:
                return self._OPS

            @property
            def required_permissions(self) -> tuple[str, ...]:
                return ("documents:read",)

            @property
            def input_schema(self) -> type[DocumentSkillInput]:
                return DocumentSkillInput

            @property
            def output_schema(self) -> type[DocumentSkillOutput]:
                return DocumentSkillOutput

            async def execute(self, skill_input: Any, context: ExecutionContext) -> SkillResult:
                validated = DocumentSkillInput.model_validate(skill_input)
                observed_inputs.append((validated.search_query, validated.policy_topic))
                await embedder.embed_query(
                    search_query=validated.search_query,
                    policy_topic=validated.policy_topic,
                    context=context,
                )
                out = DocumentSkillOutput(operation="search_documents", excerpt_count=0, excerpts=[])
                return SkillResult(
                    skill_name=self.name,
                    operation="search_documents",
                    summary="Searched documents.",
                    data=out.model_dump(mode="json"),
                    sources=[],
                    is_synthetic=True,
                )

        class _StubIntentService:
            async def detect_intent(self, _query: str) -> IntentDetectionExecution:
                # Model emits PII inside entities even for a clean prompt.
                return IntentDetectionExecution(
                    result=IntentDetectionResult(
                        normalized_query="check policy for alice@example.com",
                        intent=IntentName.SEARCH_DOCUMENTS,
                        entities=IntentEntities(
                            search_query="policy rules for alice@example.com SSN 123-45-6789",
                            policy_topic="leave policy phone +1-555-999-1111",
                        ),
                        required_parameters_missing=[],
                        requires_clarification=False,
                        is_supported=True,
                        confidence=0.95,
                        is_low_confidence=False,
                    ),
                    provider="gemini",
                    model="gemini-3.5-flash-lite",
                    latency_ms=1.0,
                )

        registry = SkillRegistry()
        registry.register(_EmbeddingDocumentSkill())
        agent = SkillBasedAgent(
            intent_service=_StubIntentService(),
            llm_service=llm_service,
            registry=registry,
            settings=settings,
            guardrails=guardrails,
        )

        res = asyncio.run(
            agent.handle_query(
                "check company leave policy",
                context=ExecutionContext(
                    request_id="req-agent-sanitize-embed",
                    granted_permissions=frozenset(["documents:read"]),
                ),
            )
        )
        assert res.status == "completed"
        assert len(observed_inputs) == 1
        sq, pt = observed_inputs[0]
        assert sq is not None and "alice@example.com" not in sq and "123-45-6789" not in sq
        assert pt is not None and "555-999-1111" not in pt
        sent = fake_models.embed_content_calls[0]["contents"][0]
        assert "alice@example.com" not in sent
        assert "123-45-6789" not in sent
        assert "555-999-1111" not in sent
