"""Domain exceptions for Phase 6 Guardrails enforcement."""


class GuardrailError(Exception):
    """Base exception for guardrail configuration, blocking, and internal failures."""

    def __init__(self, message: str, *, category: str = "guardrail_error") -> None:
        super().__init__(message)
        self.message = message
        self.category = category


class GuardrailConfigurationError(GuardrailError):
    """Raised when required guardrail configuration or production enforcement is invalid."""

    def __init__(self, message: str) -> None:
        super().__init__(message, category="guardrail_configuration")


class GuardrailBlockedError(GuardrailError):
    """Raised when an adversarial, injected, or unsafe payload is blocked by guardrails."""


class GuardrailEmbeddingBlockedError(GuardrailBlockedError):
    """Raised when pre-embedding sanitization blocks secret-bearing or unsafe query text."""


class GuardrailInternalError(GuardrailError):
    """Raised when an internal guardrail stage fails under fail-closed policy."""
