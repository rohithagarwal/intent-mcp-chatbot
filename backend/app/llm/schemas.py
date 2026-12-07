"""Provider-agnostic Pydantic schemas for LLM requests and responses."""

from typing import Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

T = TypeVar("T", bound=BaseModel)


class LLMMessage(BaseModel):
    """A single chat message normalized across LLM providers."""

    role: Literal["system", "user", "assistant"]
    content: str = Field(min_length=1, max_length=50000)

    @field_validator("content")
    @classmethod
    def ensure_non_blank_content(cls, value: str) -> str:
        """Reject whitespace-only messages."""
        stripped = value.strip()
        if not stripped:
            raise ValueError("Message content must not be empty or whitespace-only.")
        return stripped


class LLMRequest(BaseModel):
    """Normalized generation request passed to an LLM provider adapter."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    messages: list[LLMMessage] = Field(min_length=1)
    model: str | None = Field(default=None, min_length=1)
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    max_output_tokens: int | None = Field(default=None, ge=1, le=65536)
    response_schema: type[BaseModel] | None = Field(default=None)

    @field_validator("response_schema")
    @classmethod
    def validate_response_schema(
        cls, value: type[BaseModel] | None
    ) -> type[BaseModel] | None:
        """Ensure response_schema, when supplied, is a Pydantic BaseModel subclass."""
        if value is not None and not (isinstance(value, type) and issubclass(value, BaseModel)):
            raise TypeError("response_schema must be a Pydantic BaseModel subclass.")
        return value

    @model_validator(mode="after")
    def validate_has_non_system_message(self) -> "LLMRequest":
        """Ensure at least one user or assistant message is present for generation."""
        if not any(msg.role != "system" for msg in self.messages):
            raise ValueError("LLMRequest must include at least one non-system message.")
        return self


class LLMUsage(BaseModel):
    """Token consumption reported by the LLM provider."""

    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None


class LLMResponse(BaseModel):
    """Normalized text/JSON response returned by a provider adapter."""

    content: str
    provider: str
    model: str
    usage: LLMUsage | None = None
    latency_ms: float = 0.0
    finish_reason: str | None = None


class StructuredLLMResult(BaseModel, Generic[T]):
    """Validated structured response combining the parsed Pydantic model and metadata."""

    data: T
    raw_text: str
    provider: str
    model: str
    usage: LLMUsage | None = None
    latency_ms: float = 0.0
    finish_reason: str | None = None


EMBEDDING_DIMENSIONS = 1536
# 2000 is our conservative safety limit below gemini-embedding-001's advertised 2048-token max.
EMBEDDING_MAX_INPUT_TOKENS = 2000

EmbeddingTaskType = Literal["RETRIEVAL_DOCUMENT", "RETRIEVAL_QUERY"]


class EmbeddingRequest(BaseModel):
    """Normalized embedding request enforcing fixed 1536 dimensions and 2000-token safety cap."""

    model_config = ConfigDict(extra="forbid")

    texts: list[str] = Field(min_length=1, max_length=100)
    model: str | None = Field(default=None, min_length=1)
    task_type: EmbeddingTaskType = "RETRIEVAL_DOCUMENT"
    output_dimensionality: Literal[1536] = EMBEDDING_DIMENSIONS
    max_input_tokens: Literal[2000] = EMBEDDING_MAX_INPUT_TOKENS
    title: str | None = Field(default=None, max_length=255)

    @field_validator("texts")
    @classmethod
    def ensure_non_empty_texts(cls, values: list[str]) -> list[str]:
        """Reject empty or whitespace-only embedding inputs without silent truncation."""
        cleaned: list[str] = []
        for idx, item in enumerate(values):
            if not isinstance(item, str) or not item.strip():
                raise ValueError(f"Embedding text at index {idx} must be a non-empty string.")
            cleaned.append(item)
        return cleaned


class EmbeddingResponse(BaseModel):
    """Normalized embedding response returned by an LLM provider adapter."""

    model_config = ConfigDict(extra="forbid")

    embeddings: list[list[float]] = Field(min_length=1)
    provider: str
    model: str
    dimensions: Literal[1536] = EMBEDDING_DIMENSIONS
    latency_ms: float = 0.0
