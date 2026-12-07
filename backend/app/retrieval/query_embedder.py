"""Sanitized query-embedding helper gating model-produced inputs before Gemini embeddings."""

from __future__ import annotations

from dataclasses import dataclass

from app.guardrails.exceptions import GuardrailConfigurationError
from app.guardrails.service import GuardrailsService
from app.services.llm_service import LLMService
from app.skills.schemas import ExecutionContext


@dataclass(frozen=True, slots=True)
class EmbeddedDocumentQuery:
    """Result of pre-embedding guardrails sanitization and Gemini RETRIEVAL_QUERY embedding."""

    sanitized_search_query: str | None
    sanitized_policy_topic: str | None
    embedded_text: str
    embedding: list[float]
    model: str
    dimensions: int


def build_document_embedding_query_text(
    *,
    search_query: str | None,
    policy_topic: str | None,
) -> str:
    """Combine sanitized search_query and policy_topic into one canonical embedding string."""
    parts: list[str] = []
    if policy_topic:
        parts.append(f"Topic: {policy_topic}")
    if search_query:
        parts.append(search_query)
    return "\n".join(parts).strip()


class DocumentQueryEmbedder:
    """Enforces GuardrailsService sanitization on search_query/policy_topic prior to embed_texts."""

    def __init__(
        self,
        *,
        llm_service: LLMService,
        guardrails: GuardrailsService | None,
    ) -> None:
        if guardrails is None:
            raise GuardrailConfigurationError(
                "DocumentQueryEmbedder requires an active GuardrailsService instance."
            )
        self._llm_service = llm_service
        self._guardrails = guardrails

    async def embed_query(
        self,
        *,
        search_query: str | None = None,
        policy_topic: str | None = None,
        context: ExecutionContext | None = None,
    ) -> EmbeddedDocumentQuery:
        """Sanitize inputs fail-closed, validate token limit <= 2000, and embed query text."""
        safe_query, safe_topic = self._guardrails.sanitize_embedding_inputs(
            search_query=search_query,
            policy_topic=policy_topic,
            context=context,
        )
        combined = build_document_embedding_query_text(
            search_query=safe_query,
            policy_topic=safe_topic,
        )
        if not combined:
            raise ValueError(
                "At least one non-empty search_query or policy_topic is required for query embedding."
            )

        response = await self._llm_service.embed_texts(
            [combined],
            task_type="RETRIEVAL_QUERY",
        )
        return EmbeddedDocumentQuery(
            sanitized_search_query=safe_query,
            sanitized_policy_topic=safe_topic,
            embedded_text=combined,
            embedding=response.embeddings[0],
            model=response.model,
            dimensions=response.dimensions,
        )
