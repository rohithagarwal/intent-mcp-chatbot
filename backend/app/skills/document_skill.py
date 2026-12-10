"""Document skill retrieving relevant excerpts from policy and knowledge documents."""

from collections.abc import Mapping
import inspect
from types import MappingProxyType
from typing import Any

from pydantic import BaseModel, ValidationError

from app.intent.schemas import IntentName
from app.mcp.exceptions import MCPBackpressureError
from app.skills.base import BaseSkill, SkillExecutionError
from app.skills.providers.protocols import DocumentDataProvider
from app.skills.schemas import (
    DocumentExcerptRecord,
    DocumentSkillInput,
    DocumentSkillOutput,
    ExecutionContext,
    SkillOperationSpec,
    SkillResult,
)


class DocumentSkill(BaseSkill):
    """Skill for policy and document retrieval via a DocumentDataProvider."""

    _OPERATIONS: dict[IntentName, SkillOperationSpec] = {
        IntentName.SEARCH_DOCUMENTS: SkillOperationSpec(
            operation="search_documents",
            entity_arg_map={
                "policy_topic": "policy_topic",
                "document_name": "document_name",
                "search_query": "search_query",
            },
            query_fallback_arg="search_query",
        ),
        IntentName.COMPARE_PROJECTS_WITH_POLICY: SkillOperationSpec(
            operation="search_documents",
            entity_arg_map={
                "policy_topic": "policy_topic",
                "document_name": "document_name",
            },
        ),
        IntentName.GENERATE_REPORT: SkillOperationSpec(
            operation="search_documents",
            entity_arg_map={
                "policy_topic": "policy_topic",
                "document_name": "document_name",
                "search_query": "search_query",
            },
            query_fallback_arg="search_query",
        ),
    }
    _OPERATIONS[IntentName.GENERATE_REPORT_AND_DRAFT_EMAIL] = _OPERATIONS[IntentName.GENERATE_REPORT]

    def __init__(
        self,
        provider: Any,
        *,
        include_synthetic: bool | None = None,
        top_k: int | None = None,
    ) -> None:
        self._provider = provider
        self._include_synthetic = include_synthetic
        self._top_k = top_k

    @property
    def name(self) -> str:
        return "document"

    @property
    def description(self) -> str:
        return "Search company policies and documents and return source-referenced excerpts."

    @property
    def supported_intents(self) -> tuple[IntentName, ...]:
        return tuple(self._OPERATIONS.keys())

    @property
    def operations(self) -> Mapping[IntentName, SkillOperationSpec]:
        return MappingProxyType(self._OPERATIONS)

    @property
    def required_permissions(self) -> tuple[str, ...]:
        return ("documents:read",)

    @property
    def input_schema(self) -> type[BaseModel]:
        return DocumentSkillInput

    @property
    def output_schema(self) -> type[BaseModel]:
        return DocumentSkillOutput

    async def execute(
        self,
        skill_input: BaseModel,
        context: ExecutionContext,
    ) -> SkillResult:
        """Validate input, search documents, and return source-attributed excerpts."""
        del context
        try:
            validated_input = DocumentSkillInput.model_validate(skill_input)
        except MCPBackpressureError:
            raise
        except ValidationError as exc:
            raise SkillExecutionError("Invalid document skill input parameters.") from exc

        try:
            kwargs: dict[str, Any] = {
                "policy_topic": validated_input.policy_topic,
                "document_name": validated_input.document_name,
                "search_query": validated_input.search_query,
            }
            semantic_fn = getattr(self._provider, "semantic_search_documents", None)
            if callable(semantic_fn) and (self._top_k is not None or self._include_synthetic is not None):
                raw_items = await semantic_fn(
                    **kwargs,
                    top_k=self._top_k,
                    include_synthetic=self._include_synthetic,
                )
            else:
                sig = inspect.signature(self._provider.search_documents)
                if "top_k" in sig.parameters and self._top_k is not None:
                    kwargs["top_k"] = self._top_k
                if "include_synthetic" in sig.parameters and self._include_synthetic is not None:
                    kwargs["include_synthetic"] = self._include_synthetic
                raw_items = await self._provider.search_documents(**kwargs)
            excerpts = [DocumentExcerptRecord.model_validate(item) for item in raw_items]
        except MCPBackpressureError:
            raise
        except ValidationError as exc:
            raise SkillExecutionError("Document provider returned invalid excerpt schema.") from exc
        except Exception as exc:  # noqa: BLE001
            raise SkillExecutionError("Document provider search failed.") from exc

        sources = list(
            dict.fromkeys(
                item.source_citation
                if item.source_citation
                else f"synthetic_demo_docs:{item.document_name} ({item.section})"
                for item in excerpts
            )
        )
        all_synthetic = all(item.is_synthetic for item in excerpts) if excerpts else (
            True if self._include_synthetic is None else bool(self._include_synthetic)
        )
        output = DocumentSkillOutput(
            operation=validated_input.operation,
            excerpt_count=len(excerpts),
            excerpts=excerpts,
            sources=sources,
            is_synthetic=all_synthetic,
        )
        if not excerpts:
            summary = "No matching document excerpts were found for the query."
        else:
            summary_label = "synthetic document" if all_synthetic else "document"
            summary = f"Retrieved {len(excerpts)} {summary_label} excerpt(s)."
        return SkillResult(
            skill_name=self.name,
            operation=validated_input.operation,
            summary=summary,
            data=output.model_dump(mode="json"),
            sources=output.sources,
            is_synthetic=output.is_synthetic,
        )
