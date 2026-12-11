"""Deterministic validation rules for Phase 3 intent detection outputs."""

import re

from app.intent.catalog import FIELD_TO_PARAMETER_GROUP, INTENT_CATALOG, PARAMETER_GROUPS
from app.intent.schemas import (
    IntentDetectionResult,
    IntentEntities,
    IntentInputError,
    IntentName,
    LLMIntentOutput,
    MissingParameterGroup,
    sanitize_text,
)

_UNRESOLVED_DEPT_REF_RE = re.compile(
    r"\b(?:that|this|their|his|her)\s+department\b",
    re.IGNORECASE,
)

_KNOWN_DEPARTMENTS: tuple[str, ...] = (
    "AI Engineering",
    "Platform Engineering",
    "Enterprise Operations",
    "Cloud Infrastructure",
    "Security & Compliance",
    "Data Engineering",
    "Product Management",
    "Quality Assurance",
    "Developer Experience",
    "Customer Solutions",
)
_DEPT_HEAD_PREFIX_RE = re.compile(
    r"\b(?:the\s+)?([A-Za-z][A-Za-z &]{1,40}?)\s+(?:department\s+head|dept\s+head)\b",
    re.IGNORECASE,
)
_MAILTO_RE = re.compile(
    r"\[([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})\]\(mailto:[^)]+\)",
    re.IGNORECASE,
)
_EMAIL_IN_QUERY_RE = re.compile(
    r"\b([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})\b",
)
_HOURS_IN_QUERY_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*(?:hours?|hrs?)\b", re.IGNORECASE)


def _enrich_timesheet_entities(
    normalized_query: str,
    intent: IntentName,
    entities: IntentEntities,
) -> IntentEntities:
    """Deterministically extract hours when Gemini omits numeric hours on timesheet intents."""
    if intent not in {IntentName.LOG_TIMESHEET, IntentName.UPDATE_TIMESHEET}:
        return entities
    if entities.hours is None and entities.start_time is None:
        matches = _HOURS_IN_QUERY_RE.findall(normalized_query)
        if matches:
            try:
                val = float(matches[-1])
                if 0.0 < val <= 24.0:
                    return entities.model_copy(update={"hours": val})
            except ValueError:
                pass
    return entities


def _extract_explicit_email(normalized_query: str) -> str | None:
    """Extract an explicit email address (plain or markdown mailto) from the query."""
    mailto_match = _MAILTO_RE.search(normalized_query)
    if mailto_match:
        return mailto_match.group(1).strip().lower()
    email_match = _EMAIL_IN_QUERY_RE.search(normalized_query)
    if email_match:
        return email_match.group(1).strip().lower()
    return None


def _infer_department_for_head_recipient(
    normalized_query: str,
    intent: IntentName,
    entities: IntentEntities,
) -> tuple[IntentEntities, bool]:
    """Populate department_name / recipient_name when a department-head recipient names the department."""
    if intent not in {IntentName.DRAFT_EMAIL, IntentName.GENERATE_REPORT_AND_DRAFT_EMAIL}:
        return entities, False

    rec_name = (entities.recipient_name or "").strip()
    rec_lower = rec_name.casefold()
    query_lower = normalized_query.casefold()
    mentions_head = (
        "department head" in rec_lower
        or "head of" in rec_lower
        or "dept head" in rec_lower
        or "department head" in query_lower
        or "head of" in query_lower
        or "dept head" in query_lower
    )
    if not mentions_head:
        return entities, False

    dept_name = entities.department_name
    if dept_name is None:
        for dept in _KNOWN_DEPARTMENTS:
            dept_lower = dept.casefold()
            if dept_lower in rec_lower or dept_lower in query_lower:
                dept_name = dept
                break

    if dept_name is None:
        return entities, False

    updates: dict[str, object] = {}
    if entities.department_name is None:
        updates["department_name"] = dept_name
    if entities.recipient_name is None and entities.recipient_email is None:
        updates["recipient_name"] = f"{dept_name} department head"
    if updates:
        return entities.model_copy(update=updates), True
    return entities, True


def validate_and_normalize_query(raw_query: str, *, max_length: int = 4000) -> str:
    """Validate query length and normalize whitespace before calling the LLM."""
    if not isinstance(raw_query, str):
        raise IntentInputError("Query must be a string.")
    if len(raw_query) > max_length:
        raise IntentInputError(f"Query exceeds the maximum length of {max_length} characters.")

    normalized = sanitize_text(raw_query, max_length=max_length)
    if not normalized:
        raise IntentInputError("Query must not be empty or whitespace-only.")
    return normalized


def _group_satisfied(group: MissingParameterGroup, entities: IntentEntities) -> bool:
    """Return True if at least one accepted field in the group is populated."""
    return any(getattr(entities, field_name) is not None for field_name in group.accepted_fields)


def _build_fallback_clarification(
    intent: IntentName,
    missing_groups: list[MissingParameterGroup],
) -> str:
    """Produce a deterministic, user-safe clarification question when LLM omits one."""
    definition = INTENT_CATALOG[intent]
    if missing_groups:
        labels = [group.parameter_group.replace("_", " ") for group in missing_groups]
        if len(labels) == 1:
            return f"Could you specify the {labels[0]} you are referring to?"
        return f"Could you specify the {', '.join(labels[:-1])} and {labels[-1]}?"
    return definition.clarification_prompt_hint or (
        "Could you clarify what specific information you are looking for?"
    )


def _ensure_safe_summary(llm_output: LLMIntentOutput) -> str:
    """Return a sanitized, non-empty user-safe classification summary."""
    if llm_output.classification_summary:
        return llm_output.classification_summary
    if llm_output.intent == IntentName.UNSUPPORTED:
        return "Request falls outside the supported enterprise assistant capabilities."
    if llm_output.intent == IntentName.AMBIGUOUS:
        return "Query is ambiguous and requires clarification before proceeding."
    if llm_output.intent == IntentName.GENERAL_CONVERSATION:
        return "General conversational or assistant capability inquiry."
    return f"Classified user request under '{llm_output.intent.value}'."


def validate_intent_output(
    normalized_query: str,
    llm_output: LLMIntentOutput,
    *,
    min_confidence: float = 0.55,
) -> IntentDetectionResult:
    """Enforce INTENT_CATALOG invariants and resolve contradictory model outputs."""
    definition = INTENT_CATALOG[llm_output.intent]
    entities = _enrich_timesheet_entities(normalized_query, llm_output.intent, llm_output.entities)
    extracted_explicit_email = False
    if llm_output.intent in {IntentName.DRAFT_EMAIL, IntentName.GENERATE_REPORT_AND_DRAFT_EMAIL}:
        if entities.recipient_email is None:
            explicit_email = _extract_explicit_email(normalized_query)
            if explicit_email is not None:
                entities = entities.model_copy(update={"recipient_email": explicit_email})
                extracted_explicit_email = True
    entities, inferred_head_dept = _infer_department_for_head_recipient(
        normalized_query,
        llm_output.intent,
        entities,
    )
    is_low_confidence = llm_output.confidence < min_confidence
    classification_summary = _ensure_safe_summary(llm_output)

    if llm_output.intent == IntentName.UNSUPPORTED:
        return IntentDetectionResult(
            normalized_query=normalized_query,
            intent=IntentName.UNSUPPORTED,
            entities=entities,
            required_parameters_missing=[],
            requires_clarification=False,
            clarification_question=None,
            is_supported=False,
            confidence=llm_output.confidence,
            is_low_confidence=is_low_confidence,
            classification_summary=classification_summary,
        )

    if llm_output.intent == IntentName.GENERAL_CONVERSATION:
        return IntentDetectionResult(
            normalized_query=normalized_query,
            intent=IntentName.GENERAL_CONVERSATION,
            entities=entities,
            required_parameters_missing=[],
            requires_clarification=False,
            clarification_question=None,
            is_supported=True,
            confidence=llm_output.confidence,
            is_low_confidence=is_low_confidence,
            classification_summary=classification_summary,
        )

    # Collect missing parameter groups deterministically without duplicates.
    missing_by_name: dict[str, MissingParameterGroup] = {}

    for group in definition.required_groups:
        if not _group_satisfied(group, entities):
            missing_by_name[group.parameter_group] = group

    for field_name in llm_output.required_parameters_missing:
        group = FIELD_TO_PARAMETER_GROUP.get(field_name)
        if group is not None and not _group_satisfied(group, entities):
            missing_by_name[group.parameter_group] = group

    # If get_department_info has an unresolved reference (e.g., "that department")
    # or was flagged for clarification without a department_name, represent the missing group.
    if llm_output.intent == IntentName.GET_DEPARTMENT_INFO and entities.department_name is None:
        if llm_output.requires_clarification or _UNRESOLVED_DEPT_REF_RE.search(normalized_query):
            dept_group = PARAMETER_GROUPS["department_identifier"]
            missing_by_name[dept_group.parameter_group] = dept_group

    # Enforce clarification when generate_report lacks both report_type and any meaningful scope filter.
    if llm_output.intent == IntentName.GENERATE_REPORT:
        spec_group = PARAMETER_GROUPS["report_specification"]
        has_scope_hint = _group_satisfied(spec_group, entities) or any(
            getattr(entities, extra_f) is not None
            for extra_f in ("policy_topic", "time_period", "start_date", "end_date")
        )
        if not has_scope_hint:
            missing_by_name[spec_group.parameter_group] = spec_group

    # Enforce department clarification when recipient refers generically to a department head
    # without specifying which department.
    if llm_output.intent in {IntentName.DRAFT_EMAIL, IntentName.GENERATE_REPORT_AND_DRAFT_EMAIL}:
        rec_name = (entities.recipient_name or "").strip().casefold()
        if rec_name and ("department head" in rec_name or "head of department" in rec_name or rec_name in {"dept head", "head"}):
            if entities.department_name is None:
                dept_group = PARAMETER_GROUPS["department_identifier"]
                missing_by_name[dept_group.parameter_group] = dept_group

    missing_groups = list(missing_by_name.values())

    if llm_output.intent == IntentName.AMBIGUOUS:
        requires_clarification = True
    elif (inferred_head_dept or extracted_explicit_email) and not missing_groups:
        requires_clarification = False
    else:
        requires_clarification = bool(missing_groups) or llm_output.requires_clarification

    if requires_clarification:
        clarification_question = (
            llm_output.clarification_question
            or _build_fallback_clarification(llm_output.intent, missing_groups)
        )
    else:
        clarification_question = None

    return IntentDetectionResult(
        normalized_query=normalized_query,
        intent=llm_output.intent,
        entities=entities,
        required_parameters_missing=missing_groups,
        requires_clarification=requires_clarification,
        clarification_question=clarification_question,
        is_supported=definition.is_supported_intent,
        confidence=llm_output.confidence,
        is_low_confidence=is_low_confidence,
        classification_summary=classification_summary,
    )
