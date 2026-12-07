"""Application-level LLM orchestration service with retries and Pydantic validation."""

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
import math
import random
import re
import time
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from app.config import EMBEDDING_DIMENSIONS, EMBEDDING_MAX_INPUT_TOKENS, Settings
from app.llm.base import BaseLLMProvider
from app.llm.exceptions import (
    LLMError,
    LLMInputLimitError,
    LLMMalformedResponseError,
    LLMRateLimitError,
)
from app.llm.schemas import (
    EmbeddingRequest,
    EmbeddingResponse,
    EmbeddingTaskType,
    LLMMessage,
    LLMRequest,
    LLMResponse,
    StructuredLLMResult,
)
from app.utils.logging import get_logger

T = TypeVar("T", bound=BaseModel)

_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL | re.IGNORECASE)


def _extract_json_payload(raw_text: str) -> str:
    """Strip an outer markdown JSON code fence if a provider wrapped the JSON payload."""
    stripped = raw_text.strip()
    match = _CODE_FENCE_RE.match(stripped)
    if match:
        return match.group(1).strip()
    return stripped


class _RollingOperationLimiter:
    """Per-process rolling 60-second attempt limiter protecting one Gemini quota pool."""

    def __init__(
        self,
        *,
        max_calls_per_minute: int,
        operation_label: str,
        window_seconds: float = 60.0,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_calls = max(1, int(max_calls_per_minute))
        self._label = operation_label
        self._window_seconds = max(1.0, float(window_seconds))
        self._monotonic = monotonic_fn
        self._timestamps: deque[float] = deque()
        self._lock: asyncio.Lock | None = None
        self._lock_loop: asyncio.AbstractEventLoop | None = None

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        return self._lock

    async def acquire_or_raise(self, *, provider: str) -> None:
        """Consume one provider attempt slot or raise non-retryable LLMRateLimitError."""
        now = self._monotonic()
        async with self._get_lock():
            cutoff = now - self._window_seconds
            while self._timestamps and self._timestamps[0] <= cutoff:
                self._timestamps.popleft()
            if len(self._timestamps) >= self._max_calls:
                wait_seconds = (self._timestamps[0] + self._window_seconds) - now
                retry_after = float(max(1, int(math.ceil(max(0.001, wait_seconds)))))
                raise LLMRateLimitError(
                    f"LLM {self._label} rate limit exceeded. Please retry shortly.",
                    provider=provider,
                    retry_after_seconds=retry_after,
                    retryable=False,
                )
            self._timestamps.append(now)


class LLMService:
    """High-level LLM service providing retries, structured validation, and safe logging."""

    def __init__(
        self,
        provider: BaseLLMProvider,
        settings: Settings,
        *,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter_fn: Callable[[float, float], float] = random.uniform,
        monotonic_fn: Callable[[], float] = time.monotonic,
        concurrency_acquire_timeout_seconds: float = 10.0,
    ) -> None:
        self._provider = provider
        self._default_model = settings.llm_model
        self._default_embedding_model = settings.embedding_model
        self._embedding_dimensions = settings.embedding_dimensions
        self._embedding_max_input_tokens = settings.embedding_max_input_tokens
        self._embedding_batch_size = settings.embedding_batch_size
        self._max_retries = settings.llm_max_retries
        self._retry_on_rate_limit = settings.llm_retry_on_rate_limit
        self._retry_base_delay = settings.llm_retry_base_delay_seconds
        self._retry_max_delay = settings.llm_retry_max_delay_seconds
        self._max_concurrent_llm_requests = settings.max_concurrent_llm_requests
        self._concurrency_acquire_timeout = max(0.05, float(concurrency_acquire_timeout_seconds))
        self._llm_semaphore: asyncio.Semaphore | None = None
        self._llm_semaphore_loop: asyncio.AbstractEventLoop | None = None
        self._operation_limiter_enabled = settings.llm_operation_limiter_enabled
        self._generation_limiter = (
            _RollingOperationLimiter(
                max_calls_per_minute=settings.llm_generation_rpm,
                operation_label="generation",
                monotonic_fn=monotonic_fn,
            )
            if self._operation_limiter_enabled
            else None
        )
        self._embedding_limiter = (
            _RollingOperationLimiter(
                max_calls_per_minute=settings.llm_embedding_rpm,
                operation_label="embedding",
                monotonic_fn=monotonic_fn,
            )
            if self._operation_limiter_enabled
            else None
        )
        self._sleep_fn = sleep_fn
        self._jitter_fn = jitter_fn
        self._logger = get_logger("app.services.llm")

    def _get_llm_semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._llm_semaphore is None or self._llm_semaphore_loop is not loop:
            self._llm_semaphore = asyncio.Semaphore(self._max_concurrent_llm_requests)
            self._llm_semaphore_loop = loop
        return self._llm_semaphore

    async def _run_with_llm_permit(
        self,
        op: Callable[[], Awaitable[Any]],
        *,
        operation_kind: str = "other",
    ) -> Any:
        """Check operation quota before acquiring semaphore permit and invoking the provider."""
        if operation_kind == "generation" and self._generation_limiter is not None:
            await self._generation_limiter.acquire_or_raise(
                provider=self._provider.provider_name
            )
        elif operation_kind == "embedding" and self._embedding_limiter is not None:
            await self._embedding_limiter.acquire_or_raise(
                provider=self._provider.provider_name
            )

        sem = self._get_llm_semaphore()
        try:
            await asyncio.wait_for(
                sem.acquire(),
                timeout=self._concurrency_acquire_timeout,
            )
        except asyncio.TimeoutError as exc:
            raise LLMRateLimitError(
                "LLM concurrency capacity exhausted. Please retry shortly.",
                provider=self._provider.provider_name,
                retryable=False,
            ) from exc
        try:
            return await op()
        finally:
            sem.release()

    @property
    def provider_name(self) -> str:
        """Return the active provider identifier."""
        return self._provider.provider_name

    async def generate_text(
        self,
        messages: list[LLMMessage],
        *,
        model: str | None = None,
        temperature: float | None = None,
        max_output_tokens: int | None = None,
    ) -> LLMResponse:
        """Generate a plain-text response using the configured LLM provider."""
        request = LLMRequest(
            messages=messages,
            model=model,
            temperature=temperature,
            max_output_tokens=max_output_tokens,
        )
        return await self._execute_with_retry(request)

    async def generate_structured(
        self,
        messages: list[LLMMessage],
        response_schema: type[T],
        *,
        model: str | None = None,
        temperature: float | None = None,
        max_output_tokens: int | None = None,
    ) -> StructuredLLMResult[T]:
        """Generate a JSON response and validate it locally against a Pydantic schema."""
        request = LLMRequest(
            messages=messages,
            model=model,
            temperature=temperature,
            max_output_tokens=max_output_tokens,
            response_schema=response_schema,
        )
        response = await self._execute_with_retry(request)
        json_text = _extract_json_payload(response.content)

        try:
            parsed = response_schema.model_validate_json(json_text)
        except ValidationError as exc:
            self._logger.warning(
                "Structured LLM response failed Pydantic validation",
                extra={
                    "provider": response.provider,
                    "model": response.model,
                    "schema": response_schema.__name__,
                    "validation_errors": len(exc.errors()),
                },
            )
            raise LLMMalformedResponseError(
                f"LLM response did not match schema '{response_schema.__name__}'.",
                provider=response.provider,
            ) from exc

        return StructuredLLMResult[T](
            data=parsed,
            raw_text=response.content,
            provider=response.provider,
            model=response.model,
            usage=response.usage,
            latency_ms=response.latency_ms,
            finish_reason=response.finish_reason,
        )

    async def embed_texts(
        self,
        texts: list[str],
        *,
        model: str | None = None,
        task_type: EmbeddingTaskType = "RETRIEVAL_QUERY",
        title: str | None = None,
        batch_size: int | None = None,
    ) -> EmbeddingResponse:
        """Validate every input against the 2000-token cap and embed in bounded batches."""
        if not texts:
            raise LLMInputLimitError(
                "At least one non-empty text is required for embedding.",
                provider=self._provider.provider_name,
                max_tokens=EMBEDDING_MAX_INPUT_TOKENS,
            )
        for idx, item in enumerate(texts):
            if not isinstance(item, str) or not item.strip():
                raise LLMInputLimitError(
                    f"Embedding input at index {idx} must be a non-empty string.",
                    provider=self._provider.provider_name,
                    max_tokens=EMBEDDING_MAX_INPUT_TOKENS,
                )

        effective_batch_size = (
            batch_size if batch_size is not None else self._embedding_batch_size
        )
        if not 1 <= effective_batch_size <= 100:
            raise ValueError("batch_size must be between 1 and 100.")

        target_model = model or self._default_embedding_model
        count_fn = getattr(self._provider, "count_input_tokens", None)
        embed_validated_fn = getattr(self._provider, "_embed_validated_batch", None)
        prevalidated = callable(count_fn) and callable(embed_validated_fn)

        if prevalidated:
            for idx, item in enumerate(texts):
                token_count = await self._retry_llm_call(
                    lambda t=item: count_fn(t, model=target_model),
                    model_name=target_model,
                    operation="count_input_tokens",
                )
                if token_count > self._embedding_max_input_tokens:
                    raise LLMInputLimitError(
                        f"Embedding input at index {idx} uses {token_count} tokens, "
                        f"exceeding the conservative {self._embedding_max_input_tokens}-token safety limit.",
                        provider=self._provider.provider_name,
                        token_count=token_count,
                        max_tokens=self._embedding_max_input_tokens,
                    )

        all_vectors: list[list[float]] = []
        total_latency_ms = 0.0
        resolved_model = target_model

        for start_idx in range(0, len(texts), effective_batch_size):
            batch_texts = texts[start_idx : start_idx + effective_batch_size]
            batch_request = EmbeddingRequest(
                texts=batch_texts,
                model=target_model,
                task_type=task_type,
                output_dimensionality=self._embedding_dimensions,
                max_input_tokens=self._embedding_max_input_tokens,
                title=title if task_type == "RETRIEVAL_DOCUMENT" else None,
            )
            if prevalidated:
                batch_response = await self._retry_llm_call(
                    lambda req=batch_request: embed_validated_fn(req, target_model=target_model),
                    model_name=target_model,
                    operation="embed_texts",
                    operation_kind="embedding",
                )
            else:
                batch_response = await self._retry_llm_call(
                    lambda req=batch_request: self._provider.embed_texts(req),
                    model_name=target_model,
                    operation="embed_texts",
                    operation_kind="embedding",
                )
            all_vectors.extend(batch_response.embeddings)
            total_latency_ms = round(total_latency_ms + batch_response.latency_ms, 2)
            resolved_model = batch_response.model

        self._logger.info(
            "Embedding batch execution succeeded",
            extra={
                "provider": self._provider.provider_name,
                "model": resolved_model,
                "dimensions": EMBEDDING_DIMENSIONS,
                "input_count": len(texts),
                "batch_size": effective_batch_size,
                "latency_ms": total_latency_ms,
            },
        )
        return EmbeddingResponse(
            embeddings=all_vectors,
            provider=self._provider.provider_name,
            model=resolved_model,
            dimensions=EMBEDDING_DIMENSIONS,
            latency_ms=total_latency_ms,
        )

    def _is_retryable_exception(self, exc: LLMError) -> bool:
        """Return True strictly when retry is permitted for this error class."""
        if isinstance(exc, LLMRateLimitError) and not self._retry_on_rate_limit:
            return False
        return bool(exc.retryable)

    async def _retry_llm_call(
        self,
        op: Callable[[], Awaitable[Any]],
        *,
        model_name: str,
        operation: str,
        operation_kind: str = "other",
    ) -> Any:
        """Invoke an async LLM operation with bounded exponential backoff on retryable errors."""
        total_attempts = self._max_retries + 1
        for attempt in range(total_attempts):
            try:
                return await self._run_with_llm_permit(op, operation_kind=operation_kind)
            except LLMError as exc:
                is_last_attempt = attempt >= self._max_retries
                retry_allowed = self._is_retryable_exception(exc)
                if not retry_allowed or is_last_attempt:
                    self._logger.error(
                        "LLM operation failed",
                        extra={
                            "provider": exc.provider or self._provider.provider_name,
                            "model": model_name,
                            "operation": operation,
                            "error_type": type(exc).__name__,
                            "retryable": retry_allowed,
                            "attempt": attempt + 1,
                        },
                    )
                    raise
                delay = self._compute_retry_delay(attempt, exc)
                self._logger.warning(
                    "Transient LLM error; scheduling retry",
                    extra={
                        "provider": exc.provider or self._provider.provider_name,
                        "model": model_name,
                        "operation": operation,
                        "error_type": type(exc).__name__,
                        "attempt": attempt + 1,
                        "max_attempts": total_attempts,
                        "retry_delay_seconds": delay,
                    },
                )
                if delay > 0:
                    await self._sleep_fn(delay)
        raise AssertionError("Unreachable retry loop termination")

    async def _execute_with_retry(self, request: LLMRequest) -> LLMResponse:
        """Invoke the provider with bounded exponential backoff and jitter on transient errors."""
        target_model = request.model or self._default_model
        total_attempts = self._max_retries + 1

        for attempt in range(total_attempts):
            try:
                response = await self._run_with_llm_permit(
                    lambda: self._provider.generate(request),
                    operation_kind="generation",
                )
                self._logger.info(
                    "LLM generation succeeded",
                    extra={
                        "provider": response.provider,
                        "model": response.model,
                        "latency_ms": response.latency_ms,
                        "structured": request.response_schema is not None,
                        "prompt_tokens": (
                            response.usage.prompt_tokens if response.usage else None
                        ),
                        "completion_tokens": (
                            response.usage.completion_tokens if response.usage else None
                        ),
                        "attempt": attempt + 1,
                    },
                )
                return response
            except LLMError as exc:
                is_last_attempt = attempt >= self._max_retries
                retry_allowed = self._is_retryable_exception(exc)
                if not retry_allowed or is_last_attempt:
                    self._logger.error(
                        "LLM generation failed",
                        extra={
                            "provider": exc.provider or self._provider.provider_name,
                            "model": target_model,
                            "error_type": type(exc).__name__,
                            "retryable": retry_allowed,
                            "attempt": attempt + 1,
                        },
                    )
                    raise

                delay = self._compute_retry_delay(attempt, exc)
                self._logger.warning(
                    "Transient LLM error; scheduling retry",
                    extra={
                        "provider": exc.provider or self._provider.provider_name,
                        "model": target_model,
                        "error_type": type(exc).__name__,
                        "attempt": attempt + 1,
                        "max_attempts": total_attempts,
                        "retry_delay_seconds": delay,
                    },
                )
                if delay > 0:
                    await self._sleep_fn(delay)

        raise AssertionError("Unreachable retry loop termination")

    def _compute_retry_delay(self, attempt: int, exc: LLMError) -> float:
        """Calculate bounded exponential backoff delay with full jitter."""
        exponential_cap = min(
            self._retry_max_delay,
            self._retry_base_delay * (2**attempt),
        )
        if isinstance(exc, LLMRateLimitError) and exc.retry_after_seconds is not None:
            bounded_retry_after = min(self._retry_max_delay, max(0.0, exc.retry_after_seconds))
            exponential_cap = max(exponential_cap, bounded_retry_after)

        if exponential_cap <= 0:
            return 0.0
        return round(self._jitter_fn(0.0, exponential_cap), 4)

    async def aclose(self) -> None:
        """Close the underlying LLM provider client."""
        await self._provider.aclose()
