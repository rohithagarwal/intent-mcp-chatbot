"""Google Gemini Developer API provider adapter using the official google-genai SDK."""

import asyncio
import math
import time
from typing import Any

import httpx
from google import genai
from google.genai import errors as genai_errors
from google.genai import types

from app.config import EMBEDDING_DIMENSIONS, EMBEDDING_MAX_INPUT_TOKENS, Settings
from app.llm.base import BaseLLMProvider
from app.llm.exceptions import (
    LLMAuthenticationError,
    LLMConfigurationError,
    LLMError,
    LLMInputLimitError,
    LLMMalformedResponseError,
    LLMProviderError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from app.llm.schemas import (
    EmbeddingRequest,
    EmbeddingResponse,
    LLMMessage,
    LLMRequest,
    LLMResponse,
    LLMUsage,
)


class GeminiProvider(BaseLLMProvider):
    """Adapter for the Gemini Developer API via google-genai's async client."""

    def __init__(self, settings: Settings, client: Any | None = None) -> None:
        self._default_model = settings.llm_model
        self._default_temperature = settings.llm_temperature
        self._default_max_output_tokens = settings.llm_max_output_tokens
        self._default_embedding_model = settings.embedding_model
        self._embedding_dimensions = settings.embedding_dimensions
        self._embedding_max_input_tokens = settings.embedding_max_input_tokens

        if client is not None:
            self._client = client
            return

        if settings.gemini_api_key is None:
            raise LLMConfigurationError(
                "GEMINI_API_KEY is not configured in backend/.env.",
                provider=self.provider_name,
            )

        api_key = settings.gemini_api_key.get_secret_value().strip()
        if not api_key:
            raise LLMConfigurationError(
                "GEMINI_API_KEY is empty.",
                provider=self.provider_name,
            )

        timeout_ms = max(1, int(settings.llm_timeout_seconds * 1000))
        self._client = genai.Client(
            api_key=api_key,
            vertexai=False,
            http_options=types.HttpOptions(timeout=timeout_ms),
        )

    @property
    def provider_name(self) -> str:
        return "gemini"

    async def generate(self, request: LLMRequest) -> LLMResponse:
        """Send an async generation request to Gemini Developer API."""
        target_model = request.model or self._default_model
        contents, system_instruction = self._build_contents(request.messages)

        config_kwargs: dict[str, Any] = {
            "temperature": (
                request.temperature
                if request.temperature is not None
                else self._default_temperature
            ),
            "max_output_tokens": (
                request.max_output_tokens
                if request.max_output_tokens is not None
                else self._default_max_output_tokens
            ),
        }
        if system_instruction:
            config_kwargs["system_instruction"] = system_instruction
        if request.response_schema is not None:
            config_kwargs["response_mime_type"] = "application/json"
            config_kwargs["response_json_schema"] = request.response_schema.model_json_schema()

        config = types.GenerateContentConfig(**config_kwargs)

        start = time.perf_counter()
        try:
            response = await self._client.aio.models.generate_content(
                model=target_model,
                contents=contents,
                config=config,
            )
        except LLMError:
            raise
        except Exception as exc:  # noqa: BLE001 - translated cleanly into domain exceptions
            raise self._translate_error(exc) from exc

        latency_ms = round((time.perf_counter() - start) * 1000, 2)
        return self._parse_response(response, target_model, latency_ms)

    async def count_input_tokens(self, text: str, *, model: str | None = None) -> int:
        """Count exact tokens for a single input via Gemini Developer API; fail closed on errors."""
        if not isinstance(text, str) or not text.strip():
            raise LLMInputLimitError(
                "Embedding input text must not be empty.",
                provider=self.provider_name,
                max_tokens=self._embedding_max_input_tokens,
            )

        target_model = model or self._default_embedding_model
        try:
            response = await self._client.aio.models.count_tokens(
                model=target_model,
                contents=text,
            )
        except LLMError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise self._translate_error(exc) from exc

        total_tokens = getattr(response, "total_tokens", None)
        if not isinstance(total_tokens, int) or isinstance(total_tokens, bool) or total_tokens <= 0:
            raise LLMMalformedResponseError(
                "Gemini count_tokens returned a missing or invalid token count.",
                provider=self.provider_name,
            )
        return total_tokens

    async def embed_texts(self, request: EmbeddingRequest) -> EmbeddingResponse:
        """Validate every input against the 2000-token cap via count_tokens, then embed."""
        target_model = request.model or self._default_embedding_model
        max_tokens = self._embedding_max_input_tokens
        if request.max_input_tokens != max_tokens or request.output_dimensionality != EMBEDDING_DIMENSIONS:
            raise LLMConfigurationError(
                "Embedding request dimensions or token ceiling mismatch configured policy.",
                provider=self.provider_name,
            )

        for idx, text in enumerate(request.texts):
            token_count = await self.count_input_tokens(text, model=target_model)
            if token_count > max_tokens:
                raise LLMInputLimitError(
                    f"Embedding input at index {idx} uses {token_count} tokens, "
                    f"exceeding the conservative {max_tokens}-token safety limit.",
                    provider=self.provider_name,
                    token_count=token_count,
                    max_tokens=max_tokens,
                )

        return await self._embed_validated_batch(request, target_model=target_model)

    async def _embed_validated_batch(
        self,
        request: EmbeddingRequest,
        *,
        target_model: str | None = None,
    ) -> EmbeddingResponse:
        """Call embed_content on pre-validated inputs without auto_truncate and L2-normalize."""
        resolved_model = target_model or request.model or self._default_embedding_model
        config_kwargs: dict[str, Any] = {
            "task_type": request.task_type,
            "output_dimensionality": self._embedding_dimensions,
        }
        if request.title and request.task_type == "RETRIEVAL_DOCUMENT":
            config_kwargs["title"] = request.title

        # Do NOT pass auto_truncate: unsupported by Gemini Developer API and never silently truncate.
        config = types.EmbedContentConfig(**config_kwargs)

        start = time.perf_counter()
        try:
            response = await self._client.aio.models.embed_content(
                model=resolved_model,
                contents=request.texts,
                config=config,
            )
        except LLMError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise self._translate_error(exc) from exc

        latency_ms = round((time.perf_counter() - start) * 1000, 2)
        raw_embeddings = getattr(response, "embeddings", None)
        if not isinstance(raw_embeddings, list) or len(raw_embeddings) != len(request.texts):
            raise LLMMalformedResponseError(
                "Gemini embed_content returned mismatched embedding count.",
                provider=self.provider_name,
            )

        normalized: list[list[float]] = [
            self._normalize_l2_vector(
                getattr(item, "values", None),
                expected_dimensions=self._embedding_dimensions,
            )
            for item in raw_embeddings
        ]
        return EmbeddingResponse(
            embeddings=normalized,
            provider=self.provider_name,
            model=resolved_model,
            dimensions=EMBEDDING_DIMENSIONS,
            latency_ms=latency_ms,
        )

    def _normalize_l2_vector(
        self,
        raw_values: Any,
        *,
        expected_dimensions: int = EMBEDDING_DIMENSIONS,
    ) -> list[float]:
        """Validate finite 1536-d vector values and L2-normalize MRL sub-vectors."""
        if not isinstance(raw_values, (list, tuple)) or len(raw_values) != expected_dimensions:
            raise LLMMalformedResponseError(
                f"Expected {expected_dimensions}-dimensional embedding vector from Gemini.",
                provider=self.provider_name,
            )
        floats: list[float] = []
        sq_sum = 0.0
        for raw_val in raw_values:
            if isinstance(raw_val, bool) or not isinstance(raw_val, (int, float)):
                raise LLMMalformedResponseError(
                    "Gemini embedding vector contains non-numeric values.",
                    provider=self.provider_name,
                )
            val = float(raw_val)
            if not math.isfinite(val):
                raise LLMMalformedResponseError(
                    "Gemini embedding vector contains non-finite values.",
                    provider=self.provider_name,
                )
            floats.append(val)
            sq_sum += val * val

        norm = math.sqrt(sq_sum)
        if not math.isfinite(norm) or norm <= 0.0:
            raise LLMMalformedResponseError(
                "Gemini embedding vector has zero norm and cannot be L2-normalized.",
                provider=self.provider_name,
            )
        return [val / norm for val in floats]

    async def aclose(self) -> None:
        """Close the underlying async HTTP client owned by genai.Client."""
        aio_client = getattr(self._client, "aio", None)
        if aio_client is not None and hasattr(aio_client, "aclose"):
            await aio_client.aclose()

    @staticmethod
    def _build_contents(messages: list[LLMMessage]) -> tuple[list[types.Content], str | None]:
        """Separate system instructions and map chat history into Gemini Content blocks."""
        system_parts: list[str] = []
        contents: list[types.Content] = []

        for message in messages:
            if message.role == "system":
                system_parts.append(message.content)
            elif message.role == "assistant":
                contents.append(
                    types.Content(
                        role="model",
                        parts=[types.Part.from_text(text=message.content)],
                    )
                )
            else:
                contents.append(
                    types.Content(
                        role="user",
                        parts=[types.Part.from_text(text=message.content)],
                    )
                )

        system_instruction = "\n\n".join(system_parts) if system_parts else None
        return contents, system_instruction

    def _parse_response(
        self,
        response: Any,
        model: str,
        latency_ms: float,
    ) -> LLMResponse:
        """Extract text, finish reason, and token usage from Gemini response."""
        finish_reason = self._extract_finish_reason(response)
        raw_text = getattr(response, "text", None)

        if raw_text is None or not str(raw_text).strip():
            reason_note = f" (finish_reason={finish_reason})" if finish_reason else ""
            raise LLMMalformedResponseError(
                f"Gemini returned an empty response{reason_note}.",
                provider=self.provider_name,
            )

        usage_meta = getattr(response, "usage_metadata", None)
        usage: LLMUsage | None = None
        if usage_meta is not None:
            usage = LLMUsage(
                prompt_tokens=getattr(usage_meta, "prompt_token_count", None),
                completion_tokens=getattr(usage_meta, "candidates_token_count", None),
                total_tokens=getattr(usage_meta, "total_token_count", None),
            )

        return LLMResponse(
            content=str(raw_text).strip(),
            provider=self.provider_name,
            model=model,
            usage=usage,
            latency_ms=latency_ms,
            finish_reason=finish_reason,
        )

    @staticmethod
    def _extract_finish_reason(response: Any) -> str | None:
        candidates = getattr(response, "candidates", None)
        if not candidates:
            return None
        finish = getattr(candidates[0], "finish_reason", None)
        if finish is None:
            return None
        return getattr(finish, "value", str(finish))

    def _translate_error(self, exc: Exception) -> LLMError:
        """Map SDK and transport exceptions into normalized domain errors."""
        if isinstance(exc, (TimeoutError, asyncio.TimeoutError, httpx.TimeoutException)):
            return LLMTimeoutError(
                "Gemini request timed out.",
                provider=self.provider_name,
            )

        if isinstance(exc, httpx.TransportError):
            return LLMProviderError(
                "Network transport error while communicating with Gemini API.",
                provider=self.provider_name,
                retryable=True,
            )

        if isinstance(exc, genai_errors.APIError):
            status_code = self._extract_status_code(exc)
            if status_code in (401, 403):
                return LLMAuthenticationError(
                    "Gemini authentication failed. Check GEMINI_API_KEY.",
                    provider=self.provider_name,
                )
            if status_code == 429:
                return LLMRateLimitError(
                    "Gemini rate limit or quota exceeded.",
                    provider=self.provider_name,
                )
            if status_code == 504:
                return LLMTimeoutError(
                    "Gemini server deadline exceeded (HTTP 504).",
                    provider=self.provider_name,
                )
            if isinstance(exc, genai_errors.ServerError) or (
                status_code is not None and 500 <= status_code < 600
            ):
                return LLMProviderError(
                    f"Gemini server error (HTTP {status_code or '5xx'}).",
                    provider=self.provider_name,
                    status_code=status_code,
                    retryable=True,
                )
            if isinstance(exc, genai_errors.ClientError) or (
                status_code is not None and 400 <= status_code < 500
            ):
                return LLMProviderError(
                    f"Gemini rejected the request (HTTP {status_code or '4xx'}).",
                    provider=self.provider_name,
                    status_code=status_code,
                    retryable=False,
                )
            return LLMProviderError(
                "Gemini API error encountered.",
                provider=self.provider_name,
                status_code=status_code,
                retryable=False,
            )

        return LLMProviderError(
            "Unexpected error while invoking Gemini provider.",
            provider=self.provider_name,
            retryable=False,
        )

    @staticmethod
    def _extract_status_code(exc: genai_errors.APIError) -> int | None:
        code = getattr(exc, "code", None)
        if isinstance(code, int):
            return code
        status_code = getattr(exc, "status_code", None)
        if isinstance(status_code, int):
            return status_code
        return None
