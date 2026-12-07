"""Pydantic request and response schemas for the development-only LLM test endpoint."""

from typing import Literal

from pydantic import BaseModel, Field, field_validator

from app.llm.schemas import LLMUsage


class StructuredSampleOutput(BaseModel):
    """Sample Pydantic schema used to verify Gemini structured JSON output."""

    summary: str = Field(min_length=1, description="Concise summary answering the prompt.")
    keywords: list[str] = Field(
        default_factory=list,
        max_length=5,
        description="Up to five relevant topic keywords.",
    )
    confidence: Literal["high", "medium", "low"] = Field(
        description="Model confidence level in the summary."
    )


class LLMTestPromptRequest(BaseModel):
    """Input payload for POST /api/v1/llm/test."""

    prompt: str = Field(min_length=1, max_length=4000)
    system_instruction: str | None = Field(default=None, max_length=2000)
    structured: bool = Field(
        default=False,
        description="When true, request structured JSON validated against StructuredSampleOutput.",
    )
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)

    @field_validator("prompt")
    @classmethod
    def ensure_non_blank_prompt(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Prompt must not be empty or whitespace-only.")
        return stripped

    @field_validator("system_instruction")
    @classmethod
    def normalize_system_instruction(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class LLMTestPromptResponse(BaseModel):
    """Sanitized response payload returned by POST /api/v1/llm/test."""

    provider: str
    model: str
    structured: bool
    content: str | None = None
    structured_data: StructuredSampleOutput | None = None
    usage: LLMUsage | None = None
    latency_ms: float
    finish_reason: str | None = None
