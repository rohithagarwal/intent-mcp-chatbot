"""Abstract BaseSkill contract and skill-layer exceptions."""

from abc import ABC, abstractmethod
from collections.abc import Mapping

from pydantic import BaseModel

from app.intent.schemas import IntentName
from app.skills.schemas import ExecutionContext, SkillMetadata, SkillOperationSpec, SkillResult


class SkillNotFoundError(KeyError):
    """Raised when a requested skill is not registered in SkillRegistry."""


class DuplicateSkillError(ValueError):
    """Raised when attempting to register a skill name that already exists."""


class SkillRegistrationError(ValueError):
    """Raised when a skill fails metadata, schema, or intent contract validation."""


class SkillDependencyError(ValueError):
    """Raised when skill/operation dependencies, bindings, or cycles are invalid."""


class SkillConfigurationError(ValueError):
    """Raised when trusted skill enable/disable configuration references unknown skills."""


class SkillExecutionError(RuntimeError):
    """Raised when a skill fails to execute its operation cleanly."""


class BaseSkill(ABC):
    """Contract that every modular, self-describing agent skill must implement."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Unique lowercase identifier for this skill."""

    @property
    @abstractmethod
    def description(self) -> str:
        """Clear description of what this skill does."""

    @property
    @abstractmethod
    def supported_intents(self) -> tuple[IntentName, ...]:
        """Intents this skill can participate in handling."""

    @property
    @abstractmethod
    def operations(self) -> Mapping[IntentName, SkillOperationSpec]:
        """Mapping from supported IntentName to operation/entity/dependency specs."""

    @property
    @abstractmethod
    def required_permissions(self) -> tuple[str, ...]:
        """Backend permissions required before this skill may execute."""

    @property
    def priority(self) -> int:
        """Deterministic selection priority (lower value wins; default 100)."""
        return 100

    @property
    def depends_on_skills(self) -> tuple[str, ...]:
        """Aggregate unique upstream skill dependencies declared across operations."""
        deps: list[str] = []
        for spec in self.operations.values():
            for dep in spec.depends_on_skills:
                if dep not in deps:
                    deps.append(dep)
        return tuple(deps)

    @property
    @abstractmethod
    def input_schema(self) -> type[BaseModel]:
        """Pydantic input schema class used to validate skill arguments."""

    @property
    @abstractmethod
    def output_schema(self) -> type[BaseModel]:
        """Pydantic output schema class used to validate skill results."""

    def resolve_operation_input_schema(self, intent: IntentName) -> type[BaseModel]:
        """Return the operation-specific input schema or the skill default."""
        spec = self.operations.get(intent)
        if spec is not None and spec.operation_input_schema is not None:
            return spec.operation_input_schema
        return self.input_schema

    def resolve_operation_output_schema(self, intent: IntentName) -> type[BaseModel]:
        """Return the operation-specific output schema or the skill default."""
        spec = self.operations.get(intent)
        if spec is not None and spec.operation_output_schema is not None:
            return spec.operation_output_schema
        return self.output_schema

    def metadata(self, *, enabled: bool = True) -> SkillMetadata:
        """Return immutable metadata describing this skill."""
        return SkillMetadata(
            name=self.name,
            description=self.description,
            priority=self.priority,
            enabled=enabled,
            supported_intents=self.supported_intents,
            required_permissions=self.required_permissions,
            depends_on_skills=self.depends_on_skills,
            operations=self.operations,
            input_schema_name=self.input_schema.__name__,
            output_schema_name=self.output_schema.__name__,
        )

    @abstractmethod
    async def execute(
        self,
        skill_input: BaseModel,
        context: ExecutionContext,
    ) -> SkillResult:
        """Execute the skill with pre-validated input and trusted context."""
