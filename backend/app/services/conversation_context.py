"""Session-scoped lightweight conversational context and deterministic follow-up resolution."""

from __future__ import annotations

from collections import OrderedDict
import re
import threading
import time
from typing import Any

from pydantic import BaseModel, Field

from app.intent.schemas import IntentDetectionResult, IntentEntities, IntentName

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_NEW_COMMAND_RE = re.compile(
    r"^(explain|what is|define|tell me a joke|who is the president|ignore|system prompt)\b",
    re.IGNORECASE,
)
_REFERENTIAL_RE = re.compile(
    r"\b(it|its|they|them|their|those|that|these|same|previous|earlier|other ones|"
    r"which department|who is responsible|who owns|deadline|shorter|more professional|"
    r"more concise|more formal|more friendly|subject|approve|send|attach|previous version|"
    r"excel|xlsx|pdf|csv|docx|pptx|billable)\b",
    re.IGNORECASE,
)


class PendingClarification(BaseModel):
    original_query: str
    intent: IntentName
    entities: dict[str, Any] = Field(default_factory=dict)
    missing_groups: list[str] = Field(default_factory=list)


class ConversationTurnSummary(BaseModel):
    query: str
    answer_summary: str
    intent: IntentName


class ConversationContext(BaseModel):
    """Compact session-scoped memory for multi-turn follow-ups."""

    recent_turns: list[ConversationTurnSummary] = Field(default_factory=list)
    last_intent: IntentName | None = None
    current_topic: str | None = None
    project_ids: list[str] = Field(default_factory=list)
    project_names: list[str] = Field(default_factory=list)
    project_status: str | None = None
    department_names: list[str] = Field(default_factory=list)
    employee_names: list[str] = Field(default_factory=list)
    employee_ids: list[str] = Field(default_factory=list)
    recipient_name: str | None = None
    recipient_email: str | None = None
    active_draft_id: str | None = None
    active_draft_version: int | None = None
    active_subject: str | None = None
    active_tone: str | None = None
    active_attachments: list[str] = Field(default_factory=list)
    last_report_artifact_id: str | None = None
    last_report_type: str | None = None
    last_report_format: str | None = None
    last_timesheet_ids: list[str] = Field(default_factory=list)
    time_period: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    pending_clarification: PendingClarification | None = None
    last_project_records: list[dict[str, Any]] = Field(default_factory=list)
    updated_at: float = Field(default_factory=time.time)


def _topic_for_intent(intent: IntentName) -> str | None:
    if intent in {IntentName.GET_PROJECTS, IntentName.GET_TASKS, IntentName.COMPARE_PROJECTS_WITH_POLICY}:
        return "projects"
    if intent == IntentName.GET_DEPARTMENT_INFO:
        return "departments"
    if intent == IntentName.GET_EMPLOYEE_DETAILS:
        return "employees"
    if intent in {IntentName.DRAFT_EMAIL, IntentName.GENERATE_REPORT_AND_DRAFT_EMAIL}:
        return "email"
    if intent == IntentName.GENERATE_REPORT:
        return "reports"
    if intent in {
        IntentName.LOG_TIMESHEET,
        IntentName.VIEW_TIMESHEETS,
        IntentName.UPDATE_TIMESHEET,
        IntentName.SUBMIT_TIMESHEET,
        IntentName.APPROVE_TIMESHEET,
    }:
        return "timesheets"
    if intent == IntentName.SEARCH_DOCUMENTS:
        return "documents"
    return None


def _dominant_department(records: list[dict[str, Any]]) -> str | None:
    counts: dict[str, int] = {}
    for rec in records:
        dept = rec.get("department")
        if isinstance(dept, str) and dept.strip():
            counts[dept] = counts.get(dept, 0) + 1
    if not counts:
        return None
    return max(counts.items(), key=lambda item: item[1])[0]


class ConversationContextStore:
    """Thread-safe, bounded, session-isolated in-memory conversation context store."""

    def __init__(self, *, max_sessions: int = 500, ttl_seconds: float = 3600.0) -> None:
        self._lock = threading.RLock()
        self._max_sessions = max_sessions
        self._ttl_seconds = ttl_seconds
        self._sessions: OrderedDict[str, ConversationContext] = OrderedDict()

    def get(self, principal_id: str) -> ConversationContext:
        key = principal_id or "local-demo"
        now = time.time()
        with self._lock:
            ctx = self._sessions.get(key)
            if ctx is None or (now - ctx.updated_at) > self._ttl_seconds:
                ctx = ConversationContext(updated_at=now)
                self._sessions[key] = ctx
            else:
                self._sessions.move_to_end(key)
            while len(self._sessions) > self._max_sessions:
                self._sessions.popitem(last=False)
            return ctx.model_copy(deep=True)

    def clear(self, principal_id: str) -> None:
        key = principal_id or "local-demo"
        with self._lock:
            self._sessions.pop(key, None)

    def render_for_prompt(self, principal_id: str) -> str | None:
        ctx = self.get(principal_id)
        if not ctx.recent_turns and not ctx.pending_clarification:
            return None
        lines: list[str] = []
        if ctx.current_topic:
            lines.append(f"current_topic: {ctx.current_topic}")
        if ctx.last_intent:
            lines.append(f"last_intent: {ctx.last_intent.value}")
        if ctx.project_status:
            lines.append(f"project_status: {ctx.project_status}")
        if ctx.project_names:
            lines.append(f"projects: {', '.join(ctx.project_names[:5])}")
        if ctx.department_names:
            lines.append(f"departments: {', '.join(ctx.department_names[:3])}")
        if ctx.employee_names:
            lines.append(f"employees: {', '.join(ctx.employee_names[:5])}")
        if ctx.active_draft_id:
            lines.append(
                f"active_email_draft: id={ctx.active_draft_id}, version={ctx.active_draft_version or 1}, "
                f"recipient={ctx.recipient_email or ctx.recipient_name or 'N/A'}, subject={ctx.active_subject or 'N/A'}"
            )
        if ctx.last_report_artifact_id or ctx.last_report_type:
            lines.append(
                f"last_report: id={ctx.last_report_artifact_id or 'none'}, "
                f"type={ctx.last_report_type or 'none'}, format={ctx.last_report_format or 'pdf'}"
            )
        if ctx.time_period or ctx.start_date or ctx.last_timesheet_ids:
            lines.append(
                f"timesheet_context: period={ctx.time_period or 'none'}, "
                f"range={ctx.start_date or ''}..{ctx.end_date or ''}, "
                f"last_ids={','.join(ctx.last_timesheet_ids[:3])}"
            )
        if ctx.pending_clarification:
            lines.append(
                f"pending_clarification: intent={ctx.pending_clarification.intent.value}, "
                f"original_query={ctx.pending_clarification.original_query!r}"
            )
        for turn in ctx.recent_turns[-3:]:
            lines.append(f"turn({turn.intent.value}): user={turn.query!r} -> {turn.answer_summary[:180]!r}")
        return "\n".join(lines)

    def maybe_merge_clarification(self, principal_id: str, raw_query: str) -> str:
        ctx = self.get(principal_id)
        pending = ctx.pending_clarification
        if pending is None:
            return raw_query
        stripped = raw_query.strip()
        if _NEW_COMMAND_RE.match(stripped):
            return raw_query
        has_email = bool(_EMAIL_RE.search(stripped))
        if has_email or (len(stripped) <= 100 and not stripped.lower().startswith(("explain ", "ignore "))):
            return f"{pending.original_query} ({stripped})"[:4000]
        return raw_query

    def record_turn(
        self,
        principal_id: str,
        raw_query: str,
        result: Any,
        *,
        project_records: list[dict[str, Any]] | None = None,
    ) -> None:
        key = principal_id or "local-demo"
        with self._lock:
            ctx = self._sessions.get(key) or ConversationContext()
            intent_res: IntentDetectionResult = result.intent_result
            intent = intent_res.intent

            # Do not pollute active workplace context with blocked/unsupported queries
            if result.status in {"blocked", "unsupported"}:
                if result.status == "unsupported":
                    ctx.pending_clarification = None
                    ctx.current_topic = None
                ctx.updated_at = time.time()
                self._sessions[key] = ctx
                return

            ctx.recent_turns = (
                ctx.recent_turns
                + [
                    ConversationTurnSummary(
                        query=raw_query[:300],
                        answer_summary=(result.answer or "")[:240],
                        intent=intent,
                    )
                ]
            )[-6:]
            ctx.last_intent = intent
            topic = _topic_for_intent(intent)
            if topic:
                ctx.current_topic = topic

            ent = intent_res.entities
            if ent.project_id:
                ctx.project_ids = [ent.project_id]
            if ent.project_name:
                ctx.project_names = [ent.project_name]
            if ent.project_status:
                ctx.project_status = ent.project_status
            if ent.department_name:
                ctx.department_names = [ent.department_name]
            if ent.employee_name:
                ctx.employee_names = [ent.employee_name]
            if ent.employee_id:
                ctx.employee_ids = [ent.employee_id]
            if ent.recipient_name:
                ctx.recipient_name = ent.recipient_name
            if ent.recipient_email and "REDACTED" not in ent.recipient_email:
                ctx.recipient_email = ent.recipient_email
            if ent.time_period:
                ctx.time_period = ent.time_period
            if ent.start_date:
                ctx.start_date = ent.start_date
            if ent.end_date:
                ctx.end_date = ent.end_date
            if ent.report_type:
                ctx.last_report_type = ent.report_type
            if ent.report_format:
                ctx.last_report_format = ent.report_format

            if project_records:
                ctx.last_project_records = project_records[:25]
                p_ids = [str(r["project_id"]) for r in project_records if r.get("project_id")]
                p_names = [str(r["project_name"]) for r in project_records if r.get("project_name")]
                depts = list(dict.fromkeys(str(r["department"]) for r in project_records if r.get("department")))
                if p_ids:
                    ctx.project_ids = p_ids[:10]
                if p_names:
                    ctx.project_names = p_names[:10]
                dom = _dominant_department(project_records)
                if dom:
                    ctx.department_names = [dom] + [d for d in depts if d != dom]
                elif depts:
                    ctx.department_names = depts

            if getattr(result, "generated_artifacts", None):
                art = result.generated_artifacts[-1]
                ctx.last_report_artifact_id = art.artifact_id
                ctx.last_report_type = art.report_type
                ctx.last_report_format = art.report_format

            if getattr(result, "email_draft", None):
                draft = result.email_draft
                ctx.active_draft_id = draft.get("id")
                ctx.active_draft_version = draft.get("version")
                rec_val = draft.get("recipient")
                if isinstance(rec_val, str) and "@" in rec_val and "REDACTED" not in rec_val:
                    ctx.recipient_email = rec_val
                ctx.active_subject = draft.get("subject")
                ctx.active_tone = draft.get("tone")
                ctx.active_attachments = list(draft.get("attachments") or [])

            ts_res = getattr(result, "timesheet_result", None)
            if isinstance(ts_res, dict):
                ts_ids: list[str] = []
                if isinstance(ts_res.get("entry"), dict) and ts_res["entry"].get("id"):
                    ts_ids.append(str(ts_res["entry"]["id"]))
                for item in ts_res.get("entries") or []:
                    if isinstance(item, dict) and item.get("id") and str(item["id"]) not in ts_ids:
                        ts_ids.append(str(item["id"]))
                if ts_ids:
                    ctx.last_timesheet_ids = ts_ids[:10]

            if result.status == "clarification_required":
                ctx.pending_clarification = PendingClarification(
                    original_query=raw_query[:1000],
                    intent=intent,
                    entities=ent.model_dump(exclude_none=True),
                    missing_groups=[g.parameter_group for g in intent_res.required_parameters_missing],
                )
            else:
                ctx.pending_clarification = None

            ctx.updated_at = time.time()
            self._sessions[key] = ctx
            self._sessions.move_to_end(key)


def apply_conversational_context(
    raw_query: str,
    intent_result: IntentDetectionResult,
    ctx: ConversationContext,
) -> IntentDetectionResult:
    """Deterministically resolve follow-up references using session ConversationContext."""
    intent = intent_result.intent
    if intent in {IntentName.UNSUPPORTED, IntentName.GENERAL_CONVERSATION}:
        return intent_result

    low = raw_query.casefold()
    is_referential = bool(_REFERENTIAL_RE.search(low)) or intent_result.requires_clarification
    ent = intent_result.entities
    updates: dict[str, Any] = {}

    # 1. Project / department / owner follow-ups
    if intent in {
        IntentName.GET_PROJECTS,
        IntentName.GET_TASKS,
        IntentName.GET_DEPARTMENT_INFO,
        IntentName.GET_EMPLOYEE_DETAILS,
        IntentName.COMPARE_PROJECTS_WITH_POLICY,
    } and is_referential:
        if not ent.project_status and ctx.project_status:
            updates["project_status"] = ctx.project_status
        if not ent.project_id and not ent.project_name and len(ctx.project_ids) == 1:
            updates["project_id"] = ctx.project_ids[0]
            if ctx.project_names:
                updates["project_name"] = ctx.project_names[0]
        if not ent.department_name and ctx.department_names and (
            "department" in low or "head" in low or "that" in low or "those" in low
        ):
            updates["department_name"] = ctx.department_names[0]

    # 2. Email drafting & editing follow-ups
    if intent in {IntentName.DRAFT_EMAIL, IntentName.GENERATE_REPORT_AND_DRAFT_EMAIL}:
        # Edit / approve / previous-version on an existing active draft
        is_draft_modification = bool(
            ctx.active_draft_id
            and (
                "shorter" in low
                or "more professional" in low
                or "more formal" in low
                or "more concise" in low
                or "more friendly" in low
                or "change the subject" in low
                or "previous version" in low
                or "approve" in low
                or "make it" in low
                or "add this" in low
                or "attach" in low
                or ent.draft_id
            )
        )
        if is_draft_modification:
            updates.setdefault("draft_id", ent.draft_id or ctx.active_draft_id)
            if not ent.recipient_email and ctx.recipient_email:
                updates["recipient_email"] = ctx.recipient_email
            if not ent.recipient_name and ctx.recipient_name:
                updates["recipient_name"] = ctx.recipient_name
            if not ent.email_subject and ctx.active_subject:
                updates["email_subject"] = ctx.active_subject
            if not ent.email_tone:
                if "professional" in low:
                    updates["email_tone"] = "professional"
                elif "formal" in low:
                    updates["email_tone"] = "formal"
                elif "concise" in low or "shorter" in low:
                    updates["email_tone"] = "concise"
                elif "friendly" in low:
                    updates["email_tone"] = "friendly"
                elif ctx.active_tone:
                    updates["email_tone"] = ctx.active_tone
            if not ent.artifact_id and ctx.last_report_artifact_id and "attach" in low:
                updates["artifact_id"] = ctx.last_report_artifact_id
        else:
            # New email about previously discussed projects/department
            if not ent.department_name and ctx.department_names and is_referential:
                updates["department_name"] = ctx.department_names[0]
            if not ent.project_status and ctx.project_status and is_referential:
                updates["project_status"] = ctx.project_status
            if not ent.project_id and not ent.project_name and len(ctx.project_ids) == 1 and is_referential:
                updates["project_id"] = ctx.project_ids[0]
                if ctx.project_names:
                    updates["project_name"] = ctx.project_names[0]
            if (
                not ent.recipient_name
                and not ent.recipient_email
                and ("department head" in low or "its head" in low or "to them" in low)
            ):
                updates["recipient_name"] = "department head"
            if not ent.artifact_id and ctx.last_report_artifact_id and "attach" in low:
                updates["artifact_id"] = ctx.last_report_artifact_id

    # 3. Report follow-ups
    if intent == IntentName.GENERATE_REPORT and is_referential:
        if not ent.report_type:
            if ctx.current_topic == "timesheets":
                updates["report_type"] = "timesheet"
            elif ctx.last_report_type:
                updates["report_type"] = ctx.last_report_type
            elif ctx.project_status == "delayed":
                updates["report_type"] = "delayed_projects"
            elif ctx.current_topic == "projects":
                updates["report_type"] = "project_status"
        if not ent.project_status and ctx.project_status:
            updates["project_status"] = ctx.project_status
        if not ent.department_name and ctx.department_names and ("department" in low or "those" in low):
            updates["department_name"] = ctx.department_names[0]
        if not ent.time_period and ctx.time_period:
            updates["time_period"] = ctx.time_period
        if not ent.start_date and ctx.start_date:
            updates["start_date"] = ctx.start_date
        if not ent.end_date and ctx.end_date:
            updates["end_date"] = ctx.end_date
        if not ent.report_format:
            if "excel" in low or "xlsx" in low:
                updates["report_format"] = "xlsx"
            elif "pdf" in low:
                updates["report_format"] = "pdf"
            elif ctx.last_report_format:
                updates["report_format"] = ctx.last_report_format

    # 4. Timesheet follow-ups
    if intent in {
        IntentName.VIEW_TIMESHEETS,
        IntentName.UPDATE_TIMESHEET,
        IntentName.SUBMIT_TIMESHEET,
        IntentName.APPROVE_TIMESHEET,
    } and is_referential:
        if not ent.time_period and ctx.time_period:
            updates["time_period"] = ctx.time_period
        if not ent.start_date and ctx.start_date:
            updates["start_date"] = ctx.start_date
        if not ent.end_date and ctx.end_date:
            updates["end_date"] = ctx.end_date
        if not ent.timesheet_id and ctx.last_timesheet_ids and intent in {
            IntentName.UPDATE_TIMESHEET,
            IntentName.SUBMIT_TIMESHEET,
            IntentName.APPROVE_TIMESHEET,
        }:
            updates["timesheet_id"] = ctx.last_timesheet_ids[0]

    if not updates:
        return intent_result

    merged_entities: IntentEntities = ent.model_copy(update=updates)
    remaining_missing = []
    for group in intent_result.required_parameters_missing:
        if any(getattr(merged_entities, f, None) is not None for f in group.accepted_fields):
            continue
        remaining_missing.append(group)

    return intent_result.model_copy(
        update={
            "entities": merged_entities,
            "required_parameters_missing": remaining_missing,
            "requires_clarification": bool(remaining_missing),
            "clarification_question": intent_result.clarification_question if remaining_missing else None,
        }
    )
