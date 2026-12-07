"""Extensible factory and registry for instantiating configured LLM providers."""

from collections.abc import Callable

from app.config import Settings
from app.llm.base import BaseLLMProvider
from app.llm.exceptions import LLMConfigurationError
from app.llm.providers.gemini import GeminiProvider

ProviderBuilder = Callable[[Settings], BaseLLMProvider]

_PROVIDER_REGISTRY: dict[str, ProviderBuilder] = {
    "gemini": lambda settings: GeminiProvider(settings=settings),
}


def register_llm_provider(name: str, builder: ProviderBuilder) -> None:
    """Register an LLM provider builder under a normalized lowercase name."""
    normalized = name.strip().lower()
    if not normalized:
        raise ValueError("Provider name cannot be empty.")
    _PROVIDER_REGISTRY[normalized] = builder


def get_registered_providers() -> tuple[str, ...]:
    """Return the currently registered LLM provider identifiers."""
    return tuple(sorted(_PROVIDER_REGISTRY.keys()))


def create_llm_provider(settings: Settings) -> BaseLLMProvider:
    """Instantiate the configured LLM provider adapter or raise LLMConfigurationError."""
    provider_key = settings.llm_provider.strip().lower()
    builder = _PROVIDER_REGISTRY.get(provider_key)
    if builder is None:
        available = ", ".join(get_registered_providers())
        raise LLMConfigurationError(
            f"Unsupported LLM provider '{settings.llm_provider}'. "
            f"Registered providers: {available}.",
            provider=provider_key,
        )
    return builder(settings)
