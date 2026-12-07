"""Abstract base contract for pluggable LLM provider adapters."""

from abc import ABC, abstractmethod

from app.llm.exceptions import LLMConfigurationError
from app.llm.schemas import EmbeddingRequest, EmbeddingResponse, LLMRequest, LLMResponse


class BaseLLMProvider(ABC):
    """Interface that every LLM provider adapter must implement."""

    @property
    @abstractmethod
    def provider_name(self) -> str:
        """Return the canonical lowercase identifier for this provider."""

    @abstractmethod
    async def generate(self, request: LLMRequest) -> LLMResponse:
        """Execute an asynchronous generation request against the provider."""

    async def embed_texts(self, request: EmbeddingRequest) -> EmbeddingResponse:
        """Generate dense text embeddings for one validated batch of inputs."""
        del request
        raise LLMConfigurationError(
            f"Provider '{self.provider_name}' does not support text embeddings.",
            provider=self.provider_name,
        )

    async def aclose(self) -> None:
        """Release underlying HTTP/SDK resources during application shutdown."""
        return None
