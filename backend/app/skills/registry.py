"""Extensible SkillRegistry with strict validation, lifecycle controls, and snapshots."""

import re
import types
from collections.abc import Iterable, Mapping
from types import MappingProxyType
from typing import Annotated, Any, Literal, Union, get_args, get_origin

from pydantic import BaseModel
from pydantic.fields import FieldInfo

from app.intent.schemas import IntentName
from app.skills.base import (
    BaseSkill,
    DuplicateSkillError,
    SkillConfigurationError,
    SkillDependencyError,
    SkillNotFoundError,
    SkillRegistrationError,
)
from app.skills.schemas import (
    ExecutionContext,
    InputBinding,
    SkillMetadata,
    SkillOperationSpec,
    SkillResult,
)

_SKILL_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{1,63}$")
_NON_SKILL_INTENTS = frozenset(
    {
        IntentName.AMBIGUOUS,
        IntentName.UNSUPPORTED,
        IntentName.GENERAL_CONVERSATION,
    }
)
_UNION_ORIGINS = (Union, types.UnionType)


def _is_pydantic_model_cls(candidate: object) -> bool:
    return isinstance(candidate, type) and issubclass(candidate, BaseModel)


def _unwrap_annotated(annotation: Any) -> Any:
    """Strip outer typing.Annotated metadata wrappers while preserving the base type."""
    while get_origin(annotation) is Annotated:
        args = get_args(annotation)
        if not args:
            break
        annotation = args[0]
    return annotation


def _unwrap_nullable(annotation: Any) -> tuple[bool, tuple[Any, ...]]:
    """Return (is_nullable, non_none_member_types) for an annotation."""
    annotation = _unwrap_annotated(annotation)
    origin = get_origin(annotation)
    if origin in _UNION_ORIGINS:
        args = tuple(_unwrap_annotated(a) for a in get_args(annotation))
        non_none = tuple(a for a in args if a is not type(None))
        has_none = len(non_none) < len(args)
        return has_none, non_none if non_none else (type(None),)
    if annotation is type(None):
        return True, (type(None),)
    return False, (annotation,)


def _are_annotations_compatible(source_ann: Any, target_ann: Any) -> bool:
    """Check whether values conforming to source_ann can satisfy target_ann."""
    source_ann = _unwrap_annotated(source_ann)
    target_ann = _unwrap_annotated(target_ann)

    if source_ann is Any or target_ann is Any:
        return True

    src_nullable, src_members = _unwrap_nullable(source_ann)
    tgt_nullable, tgt_members = _unwrap_nullable(target_ann)

    if src_nullable and not tgt_nullable:
        return False

    # Every possible non-None runtime type from source must satisfy at least one target member.
    for src_member in src_members:
        if src_member is type(None):
            continue
        if not any(_is_single_type_compatible(src_member, tgt) for tgt in tgt_members):
            return False
    return True


def _is_single_type_compatible(src: Any, tgt: Any) -> bool:
    src = _unwrap_annotated(src)
    tgt = _unwrap_annotated(tgt)

    src_origin = get_origin(src)
    tgt_origin = get_origin(tgt)

    if (src_origin is tuple and Ellipsis in get_args(src)) or (
        tgt_origin is tuple and Ellipsis in get_args(tgt)
    ):
        raise SkillDependencyError(
            "Variadic tuple annotations (tuple[T, ...]) are unsupported in InputBinding "
            "type checks; use list[T] or fixed-length tuple types."
        )

    if tgt is Any or src is Any:
        return True
    if src == tgt:
        return True

    if tgt_origin is Literal:
        tgt_literals = get_args(tgt)
        if src_origin is Literal:
            return all(val in tgt_literals for val in get_args(src))
        return False

    if src_origin is Literal:
        src_literals = get_args(src)
        return all(_value_matches_type(val, tgt) for val in src_literals)

    if src_origin is not None or tgt_origin is not None:
        if src_origin != tgt_origin:
            return False
        src_args = get_args(src)
        tgt_args = get_args(tgt)
        if not tgt_args:
            return True
        if len(src_args) != len(tgt_args):
            return False
        return all(_are_annotations_compatible(s, t) for s, t in zip(src_args, tgt_args))

    if isinstance(src, type) and isinstance(tgt, type):
        # In Python bool is a subclass of int; treat bool vs int/float as incompatible.
        if (src is bool) != (tgt is bool):
            return False
        if src is int and tgt is float:
            return True
        if issubclass(src, BaseModel) and issubclass(tgt, BaseModel) and not issubclass(src, tgt):
            raise SkillDependencyError(
                f"Structural BaseModel duck-typing is unsupported: '{src.__name__}' "
                f"must inherit from '{tgt.__name__}'."
            )
        return issubclass(src, tgt)

    return False


def _value_matches_type(value: Any, tgt: Any) -> bool:
    if tgt is Any:
        return True
    if isinstance(tgt, type):
        if isinstance(value, bool) != (tgt is bool):
            return False
        if isinstance(value, int) and tgt is float:
            return True
        return isinstance(value, tgt)
    return False


def _validate_binding_compatibility(
    src_field: FieldInfo,
    tgt_field: FieldInfo,
    binding: InputBinding,
    consuming_skill: str,
    intent: IntentName,
) -> None:
    """Ensure source output field type/nullability matches consuming input field."""
    src_ann = src_field.annotation
    tgt_ann = tgt_field.annotation
    if src_ann is None or tgt_ann is None:
        raise SkillDependencyError(
            f"Binding '{binding.source_skill}.{binding.source_output_field}' -> "
            f"'{consuming_skill}.{binding.target_input_field}' for intent '{intent.value}' "
            "is missing type annotations."
        )

    if not _are_annotations_compatible(src_ann, tgt_ann):
        raise SkillDependencyError(
            f"Incompatible binding types for intent '{intent.value}': "
            f"'{binding.source_skill}.{binding.source_output_field}' ({src_ann}) cannot "
            f"bind to '{consuming_skill}.{binding.target_input_field}' ({tgt_ann})."
        )


def _validate_skill_contract(skill: BaseSkill) -> str:
    """Validate self-consistency of a single BaseSkill before registration."""
    if not isinstance(skill, BaseSkill):
        raise SkillRegistrationError("Registered object must inherit from BaseSkill.")

    raw_name = getattr(skill, "name", "")
    normalized_name = raw_name.strip().lower() if isinstance(raw_name, str) else ""
    if not _SKILL_NAME_RE.match(normalized_name):
        raise SkillRegistrationError(
            f"Invalid skill name '{raw_name}'. Must match {_SKILL_NAME_RE.pattern}."
        )

    description = getattr(skill, "description", "")
    if not isinstance(description, str) or not description.strip():
        raise SkillRegistrationError(f"Skill '{normalized_name}' must declare a non-empty description.")

    if not _is_pydantic_model_cls(skill.input_schema):
        raise SkillRegistrationError(
            f"Skill '{normalized_name}' input_schema must be a Pydantic BaseModel subclass."
        )
    if not _is_pydantic_model_cls(skill.output_schema):
        raise SkillRegistrationError(
            f"Skill '{normalized_name}' output_schema must be a Pydantic BaseModel subclass."
        )

    supported = tuple(skill.supported_intents)
    if not supported:
        raise SkillRegistrationError(
            f"Skill '{normalized_name}' must declare at least one supported intent."
        )
    for intent in supported:
        if not isinstance(intent, IntentName) or intent in _NON_SKILL_INTENTS:
            raise SkillRegistrationError(
                f"Skill '{normalized_name}' declares unsupported or non-skill intent '{intent}'."
            )

    perms = tuple(skill.required_permissions)
    if not perms:
        raise SkillRegistrationError(
            f"Skill '{normalized_name}' must declare at least one required permission (deny-by-default)."
        )
    for perm in perms:
        if not isinstance(perm, str) or not perm.strip() or "*" in perm:
            raise SkillRegistrationError(
                f"Skill '{normalized_name}' has invalid permission declaration '{perm}'."
            )

    ops = skill.operations
    if set(ops.keys()) != set(supported):
        raise SkillRegistrationError(
            f"Skill '{normalized_name}' operations keys must match supported_intents."
        )

    for intent, spec in ops.items():
        if not isinstance(spec, SkillOperationSpec):
            raise SkillRegistrationError(
                f"Skill '{normalized_name}' operation for '{intent.value}' must be a SkillOperationSpec."
            )
        op_in = spec.operation_input_schema or skill.input_schema
        op_out = spec.operation_output_schema or skill.output_schema
        if not _is_pydantic_model_cls(op_in) or not _is_pydantic_model_cls(op_out):
            raise SkillRegistrationError(
                f"Skill '{normalized_name}' operation '{spec.operation}' schemas must be BaseModel subclasses."
            )

        input_fields = op_in.model_fields
        for entity_field, target_arg in spec.entity_arg_map.items():
            if target_arg not in input_fields:
                raise SkillRegistrationError(
                    f"Skill '{normalized_name}' maps entity '{entity_field}' to unknown "
                    f"input field '{target_arg}' on {op_in.__name__}."
                )
        if spec.query_fallback_arg is not None and spec.query_fallback_arg not in input_fields:
            raise SkillRegistrationError(
                f"Skill '{normalized_name}' query_fallback_arg '{spec.query_fallback_arg}' "
                f"does not exist on {op_in.__name__}."
            )

        bound_targets: set[str] = set()
        for binding in spec.input_bindings:
            if binding.source_skill == normalized_name:
                raise SkillDependencyError(
                    f"Skill '{normalized_name}' cannot bind an input to itself."
                )
            if binding.source_skill not in spec.depends_on_skills:
                raise SkillDependencyError(
                    f"Skill '{normalized_name}' binding from '{binding.source_skill}' "
                    f"must also declare '{binding.source_skill}' in depends_on_skills."
                )
            if binding.target_input_field not in input_fields:
                raise SkillDependencyError(
                    f"Skill '{normalized_name}' binding target '{binding.target_input_field}' "
                    f"does not exist on {op_in.__name__}."
                )
            bound_targets.add(binding.target_input_field)

        mapped_targets = set(spec.entity_arg_map.values()) | bound_targets | {"operation"}
        if spec.query_fallback_arg:
            mapped_targets.add(spec.query_fallback_arg)
        for field_name, field_info in input_fields.items():
            if field_info.is_required() and field_name not in mapped_targets:
                raise SkillRegistrationError(
                    f"Skill '{normalized_name}' operation '{spec.operation}' has required "
                    f"input field '{field_name}' on {op_in.__name__} with no entity map or binding."
                )

    return normalized_name


class ReadOnlySkillView:
    """Read-only facade returned by SkillRegistrySnapshot without deepcopying skill state."""

    __slots__ = ("_skill", "_frozen_operations")

    def __init__(self, skill: BaseSkill) -> None:
        object.__setattr__(self, "_skill", skill)
        frozen_ops = MappingProxyType(
            {
                intent: spec.model_copy(deep=False)
                for intent, spec in skill.operations.items()
            }
        )
        object.__setattr__(self, "_frozen_operations", frozen_ops)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("ReadOnlySkillView from SkillRegistrySnapshot is immutable.")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("ReadOnlySkillView from SkillRegistrySnapshot is immutable.")

    @property
    def name(self) -> str:
        return self._skill.name

    @property
    def description(self) -> str:
        return self._skill.description

    @property
    def priority(self) -> int:
        return self._skill.priority

    @property
    def supported_intents(self) -> tuple[IntentName, ...]:
        return self._skill.supported_intents

    @property
    def operations(self) -> Mapping[IntentName, SkillOperationSpec]:
        return self._frozen_operations

    @property
    def required_permissions(self) -> tuple[str, ...]:
        return self._skill.required_permissions

    @property
    def depends_on_skills(self) -> tuple[str, ...]:
        return self._skill.depends_on_skills

    @property
    def input_schema(self) -> type[BaseModel]:
        return self._skill.input_schema

    @property
    def output_schema(self) -> type[BaseModel]:
        return self._skill.output_schema

    def resolve_operation_input_schema(self, intent: IntentName) -> type[BaseModel]:
        return self._skill.resolve_operation_input_schema(intent)

    def resolve_operation_output_schema(self, intent: IntentName) -> type[BaseModel]:
        return self._skill.resolve_operation_output_schema(intent)

    def metadata(self, *, enabled: bool = True) -> SkillMetadata:
        return SkillMetadata(
            name=self._skill.name,
            description=self._skill.description,
            priority=self._skill.priority,
            enabled=enabled,
            supported_intents=self._skill.supported_intents,
            required_permissions=self._skill.required_permissions,
            depends_on_skills=self._skill.depends_on_skills,
            operations=self._frozen_operations,
            input_schema_name=self._skill.input_schema.__name__,
            output_schema_name=self._skill.output_schema.__name__,
        )

    async def execute(self, skill_input: BaseModel, context: ExecutionContext) -> SkillResult:
        return await self._skill.execute(skill_input, context)


class SkillRegistrySnapshot:
    """Immutable per-request view of registered skills and their enabled state."""

    __slots__ = ("_skills", "_enabled")

    def __init__(
        self,
        skills: dict[str, BaseSkill],
        enabled_flags: dict[str, bool],
    ) -> None:
        wrapped = {key: ReadOnlySkillView(skill) for key, skill in skills.items()}
        object.__setattr__(self, "_skills", MappingProxyType(wrapped))
        object.__setattr__(self, "_enabled", MappingProxyType(dict(enabled_flags)))

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("SkillRegistrySnapshot is immutable.")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("SkillRegistrySnapshot is immutable.")

    def has_skill(self, name: str) -> bool:
        """Return True if a skill with the given name exists in this snapshot."""
        return name.strip().lower() in self._skills

    def is_enabled(self, name: str) -> bool:
        """Return True if the named skill exists and is enabled in this snapshot."""
        normalized = name.strip().lower()
        return normalized in self._skills and self._enabled.get(normalized, False)

    def get(self, name: str) -> ReadOnlySkillView:
        """Retrieve a read-only skill view from this snapshot or raise SkillNotFoundError."""
        normalized = name.strip().lower()
        view = self._skills.get(normalized)
        if view is None:
            raise SkillNotFoundError(f"Skill '{normalized}' is not registered.")
        return view

    def list_metadata(self, *, include_disabled: bool = True) -> list[SkillMetadata]:
        """Return deeply immutable metadata for skills in deterministic order."""
        items: list[SkillMetadata] = []
        for key in sorted(self._skills.keys()):
            enabled = self._enabled.get(key, False)
            if not include_disabled and not enabled:
                continue
            items.append(self._skills[key].metadata(enabled=enabled))
        return items

    def find_by_intent(
        self,
        intent: IntentName,
        *,
        enabled_only: bool = True,
    ) -> list[ReadOnlySkillView]:
        """Return matching read-only skill views sorted by (priority, name)."""
        matches: list[ReadOnlySkillView] = []
        for key, view in self._skills.items():
            if enabled_only and not self._enabled.get(key, False):
                continue
            if intent in view.supported_intents:
                matches.append(view)
        matches.sort(key=lambda s: (s.priority, s.name.strip().lower()))
        return matches


class SkillRegistry:
    """Mutable startup/admin registry producing immutable per-request snapshots."""

    def __init__(self) -> None:
        self._skills: dict[str, BaseSkill] = {}
        self._enabled: dict[str, bool] = {}

    def register(self, skill: BaseSkill, *, enabled: bool = True) -> None:
        """Validate and register a skill instance, rejecting duplicates or invalid specs."""
        normalized_name = _validate_skill_contract(skill)
        if normalized_name in self._skills:
            raise DuplicateSkillError(f"Skill '{normalized_name}' is already registered.")
        self._skills[normalized_name] = skill
        self._enabled[normalized_name] = bool(enabled)

    def unregister(self, name: str, *, force: bool = False) -> tuple[str, ...]:
        """Safely remove a skill, returning any cascade-disabled dependent skills.

        When force=False, raises SkillDependencyError if any *enabled* skill depends on `name`.
        When force=True, removes `name` and transitively disables all dependent skills so no
        enabled skill remains in a broken state.
        """
        normalized_name = name.strip().lower()
        if normalized_name not in self._skills:
            raise SkillNotFoundError(f"Skill '{normalized_name}' is not registered.")

        enabled_dependents = [
            other_name
            for other_name, other_skill in sorted(self._skills.items())
            if other_name != normalized_name
            and self._enabled.get(other_name, False)
            and normalized_name in other_skill.depends_on_skills
        ]
        if enabled_dependents and not force:
            raise SkillDependencyError(
                f"Cannot unregister skill '{normalized_name}' because enabled skill(s) "
                f"{', '.join(enabled_dependents)} depend on it."
            )

        disabled_cascade: list[str] = []
        if force:
            disabled_cascade = self._cascade_disable_dependents(normalized_name)

        del self._skills[normalized_name]
        self._enabled.pop(normalized_name, None)
        return tuple(disabled_cascade)

    def _cascade_disable_dependents(self, root_skill: str) -> list[str]:
        """Transitively disable any skills depending on root_skill."""
        disabled: list[str] = []
        queue = [root_skill]
        visited = {root_skill}

        while queue:
            target = queue.pop(0)
            for other_name, other_skill in sorted(self._skills.items()):
                if other_name in visited:
                    continue
                if target in other_skill.depends_on_skills:
                    visited.add(other_name)
                    if self._enabled.get(other_name, False):
                        self._enabled[other_name] = False
                        disabled.append(other_name)
                    queue.append(other_name)
        return disabled

    def enable(self, name: str) -> None:
        """Enable a registered skill after verifying its declared dependencies exist."""
        normalized_name = name.strip().lower()
        skill = self._skills.get(normalized_name)
        if skill is None:
            raise SkillNotFoundError(f"Skill '{normalized_name}' is not registered.")

        missing_deps = [
            dep for dep in skill.depends_on_skills if dep not in self._skills
        ]
        if missing_deps:
            raise SkillDependencyError(
                f"Cannot enable skill '{normalized_name}' because required dependency "
                f"skill(s) {', '.join(missing_deps)} are not registered."
            )
        self._enabled[normalized_name] = True

    def disable(self, name: str) -> None:
        """Disable a registered skill without unregistering it."""
        normalized_name = name.strip().lower()
        if normalized_name not in self._skills:
            raise SkillNotFoundError(f"Skill '{normalized_name}' is not registered.")
        self._enabled[normalized_name] = False

    def is_enabled(self, name: str) -> bool:
        """Return True if the named skill is registered and enabled."""
        normalized_name = name.strip().lower()
        return normalized_name in self._skills and self._enabled.get(normalized_name, False)

    def apply_configuration(
        self,
        *,
        enabled_skills: Iterable[str] | None = None,
        disabled_skills: Iterable[str] = (),
    ) -> None:
        """Apply trusted startup allow/deny skill configuration, rejecting unknown names."""
        disabled_set = {item.strip().lower() for item in disabled_skills if item.strip()}
        unknown_disabled = sorted(disabled_set - set(self._skills.keys()))
        if unknown_disabled:
            raise SkillConfigurationError(
                "Unknown skill(s) in skills_disabled configuration: "
                + ", ".join(unknown_disabled)
            )

        if enabled_skills is not None:
            enabled_set = {item.strip().lower() for item in enabled_skills if item.strip()}
            unknown_enabled = sorted(enabled_set - set(self._skills.keys()))
            if unknown_enabled:
                raise SkillConfigurationError(
                    "Unknown skill(s) in skills_enabled configuration: "
                    + ", ".join(unknown_enabled)
                )
            for name in self._skills:
                self._enabled[name] = (name in enabled_set) and (name not in disabled_set)
        else:
            for name in self._skills:
                self._enabled[name] = name not in disabled_set

    def validate_all(self) -> None:
        """Validate enabled skills' cross-skill dependencies, bindings, types, and cycles."""
        for skill_name, skill in self._skills.items():
            if not self._enabled.get(skill_name, False):
                continue
            for intent, spec in skill.operations.items():
                self._validate_operation_dependencies(skill_name, skill, intent, spec)
        self._detect_dependency_cycles()

    def _validate_operation_dependencies(
        self,
        skill_name: str,
        skill: BaseSkill,
        intent: IntentName,
        spec: SkillOperationSpec,
    ) -> None:
        for dep_name in spec.depends_on_skills:
            if dep_name == skill_name:
                raise SkillDependencyError(f"Skill '{skill_name}' cannot depend on itself.")
            dep_skill = self._skills.get(dep_name)
            if dep_skill is None:
                raise SkillDependencyError(
                    f"Skill '{skill_name}' declares dependency on unregistered skill '{dep_name}'."
                )
            if intent not in dep_skill.operations:
                raise SkillDependencyError(
                    f"Skill '{skill_name}' depends on '{dep_name}' for intent '{intent.value}', "
                    f"but '{dep_name}' has no operation for that intent."
                )

        tgt_input_schema = spec.operation_input_schema or skill.input_schema
        for binding in spec.input_bindings:
            src_skill = self._skills.get(binding.source_skill)
            if src_skill is None:
                raise SkillDependencyError(
                    f"Skill '{skill_name}' binding references unregistered source skill "
                    f"'{binding.source_skill}'."
                )
            src_spec = src_skill.operations.get(intent)
            if src_spec is None or src_spec.operation != binding.source_operation:
                raise SkillDependencyError(
                    f"Skill '{skill_name}' binding references missing operation "
                    f"'{binding.source_skill}.{binding.source_operation}' for intent '{intent.value}'."
                )
            src_output_schema = src_spec.operation_output_schema or src_skill.output_schema
            if binding.source_output_field not in src_output_schema.model_fields:
                raise SkillDependencyError(
                    f"Source output field '{binding.source_output_field}' does not exist on "
                    f"{src_output_schema.__name__} for '{binding.source_skill}.{binding.source_operation}'."
                )
            if binding.target_input_field not in tgt_input_schema.model_fields:
                raise SkillDependencyError(
                    f"Target input field '{binding.target_input_field}' does not exist on "
                    f"{tgt_input_schema.__name__} for '{skill_name}.{spec.operation}'."
                )
            src_field = src_output_schema.model_fields[binding.source_output_field]
            tgt_field = tgt_input_schema.model_fields[binding.target_input_field]
            _validate_binding_compatibility(src_field, tgt_field, binding, skill_name, intent)

    def _detect_dependency_cycles(self) -> None:
        """Detect cycles in per-intent and global enabled skill dependency graphs."""
        enabled_skills = {
            name: skill
            for name, skill in self._skills.items()
            if self._enabled.get(name, False)
        }
        all_intents = {
            intent for skill in enabled_skills.values() for intent in skill.operations.keys()
        }
        for intent in all_intents:
            graph: dict[str, tuple[str, ...]] = {
                name: skill.operations[intent].depends_on_skills
                for name, skill in enabled_skills.items()
                if intent in skill.operations
            }
            self._check_graph_acyclic(graph, scope=f"intent '{intent.value}'")

        global_graph = {name: skill.depends_on_skills for name, skill in enabled_skills.items()}
        self._check_graph_acyclic(global_graph, scope="global skill graph")

    @staticmethod
    def _check_graph_acyclic(graph: dict[str, tuple[str, ...]], *, scope: str) -> None:
        state: dict[str, int] = {}

        def visit(node: str) -> None:
            current = state.get(node, 0)
            if current == 1:
                raise SkillDependencyError(
                    f"Circular skill dependency detected involving '{node}' in {scope}."
                )
            if current == 2:
                return
            state[node] = 1
            for dep in graph.get(node, ()):
                visit(dep)
            state[node] = 2

        for node_name in sorted(graph.keys()):
            if state.get(node_name, 0) == 0:
                visit(node_name)

    def has_skill(self, name: str) -> bool:
        """Return True if a skill with the given name is registered."""
        return name.strip().lower() in self._skills

    def get(self, name: str) -> BaseSkill:
        """Retrieve a registered skill by name or raise SkillNotFoundError."""
        normalized_name = name.strip().lower()
        skill = self._skills.get(normalized_name)
        if skill is None:
            raise SkillNotFoundError(f"Skill '{normalized_name}' is not registered.")
        return skill

    def list_metadata(self, *, include_disabled: bool = True) -> list[SkillMetadata]:
        """Return deeply immutable metadata for registered skills in deterministic order."""
        return self.snapshot().list_metadata(include_disabled=include_disabled)

    def find_by_intent(
        self,
        intent: IntentName,
        *,
        enabled_only: bool = True,
    ) -> list[ReadOnlySkillView]:
        """Return matching read-only skill views sorted deterministically by (priority, name)."""
        return self.snapshot().find_by_intent(intent, enabled_only=enabled_only)

    def snapshot(self) -> SkillRegistrySnapshot:
        """Capture an immutable read-only snapshot for safe per-request execution."""
        return SkillRegistrySnapshot(skills=self._skills, enabled_flags=self._enabled)
