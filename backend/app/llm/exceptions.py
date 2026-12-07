"""Domain-specific exception hierarchy for the LLM integration layer."""


class LLMError(Exception):
    """Base exception for all LLM provider and service failures."""

    def __init__(
        self,
        message: str,
        *,
        provider: str | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.provider = provider
        self.retryable = retryable


class LLMConfigurationError(LLMError):
    """Raised when LLM provider configuration or credentials are missing or invalid."""

    def __init__(self, message: str, *, provider: str | None = None) -> None:
        super().__init__(message, provider=provider, retryable=False)


class LLMAuthenticationError(LLMError):
    """Raised when the provider rejects credentials (HTTP 401/403)."""

    def __init__(self, message: str, *, provider: str | None = None) -> None:
        super().__init__(message, provider=provider, retryable=False)


class LLMRateLimitError(LLMError):
    """Raised when the provider enforces a rate limit or quota throttle (HTTP 429)."""

    def __init__(
        self,
        message: str,
        *,
        provider: str | None = None,
        retry_after_seconds: float | None = None,
        retryable: bool = True,
    ) -> None:
        super().__init__(message, provider=provider, retryable=retryable)
        self.retry_after_seconds = retry_after_seconds


class LLMTimeoutError(LLMError):
    """Raised when a provider call exceeds the configured request timeout."""

    def __init__(self, message: str, *, provider: str | None = None) -> None:
        super().__init__(message, provider=provider, retryable=True)


class LLMProviderError(LLMError):
    """Raised for upstream provider API failures or network transport errors."""

    def __init__(
        self,
        message: str,
        *,
        provider: str | None = None,
        status_code: int | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message, provider=provider, retryable=retryable)
        self.status_code = status_code


class LLMMalformedResponseError(LLMError):
    """Raised when a provider returns empty, non-JSON, or schema-invalid output."""

    def __init__(self, message: str, *, provider: str | None = None) -> None:
        super().__init__(message, provider=provider, retryable=False)


class LLMInputLimitError(LLMError):
    """Raised when an input fails pre-request validation or exceeds the safe token ceiling."""

    def __init__(
        self,
        message: str,
        *,
        provider: str | None = None,
        token_count: int | None = None,
        max_tokens: int | None = None,
    ) -> None:
        super().__init__(message, provider=provider, retryable=False)
        self.token_count = token_count
        self.max_tokens = max_tokens
