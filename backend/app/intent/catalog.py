"""Single-source declarative catalog of supported intents and parameter rules."""

from dataclasses import dataclass

from app.intent.schemas import EntityFieldName, IntentName, MissingParameterGroup

# Canonical parameter groups ensure downstream consumers never receive mixed
# raw field names and human-readable alternative descriptions.
PARAMETER_GROUPS: dict[str, MissingParameterGroup] = {
    "employee_identifier": MissingParameterGroup(
        parameter_group="employee_identifier",
        accepted_fields=["employee_name", "employee_id"],
    ),
    "customer_identifier": MissingParameterGroup(
        parameter_group="customer_identifier",
        accepted_fields=["customer_name", "customer_id"],
    ),
    "policy_reference": MissingParameterGroup(
        parameter_group="policy_reference",
        accepted_fields=["policy_topic", "document_name"],
    ),
    "department_identifier": MissingParameterGroup(
        parameter_group="department_identifier",
        accepted_fields=["department_name"],
    ),
    "project_identifier": MissingParameterGroup(
        parameter_group="project_identifier",
        accepted_fields=["project_name", "project_id"],
    ),
    "project_status_filter": MissingParameterGroup(
        parameter_group="project_status_filter",
        accepted_fields=["project_status"],
    ),
    "task_status_filter": MissingParameterGroup(
        parameter_group="task_status_filter",
        accepted_fields=["task_status"],
    ),
    "document_query": MissingParameterGroup(
        parameter_group="document_query",
        accepted_fields=["search_query", "policy_topic", "document_name"],
    ),
    "time_period_filter": MissingParameterGroup(
        parameter_group="time_period_filter",
        accepted_fields=["time_period", "start_date", "end_date"],
    ),
    "report_specification": MissingParameterGroup(
        parameter_group="report_specification",
        accepted_fields=[
            "report_type",
            "department_name",
            "employee_name",
            "employee_id",
            "project_name",
            "project_id",
            "project_status",
            "task_status",
        ],
    ),
    "report_format_choice": MissingParameterGroup(
        parameter_group="report_format_choice",
        accepted_fields=["report_format"],
    ),
    "email_recipient": MissingParameterGroup(
        parameter_group="email_recipient",
        accepted_fields=["recipient_name", "recipient_email"],
    ),
    "timesheet_project": MissingParameterGroup(
        parameter_group="timesheet_project",
        accepted_fields=["project_name", "project_id"],
    ),
    "timesheet_hours": MissingParameterGroup(
        parameter_group="timesheet_hours",
        accepted_fields=["hours", "start_time"],
    ),
}

FIELD_TO_PARAMETER_GROUP: dict[EntityFieldName, MissingParameterGroup] = {
    "employee_name": PARAMETER_GROUPS["employee_identifier"],
    "employee_id": PARAMETER_GROUPS["employee_identifier"],
    "customer_name": PARAMETER_GROUPS["customer_identifier"],
    "customer_id": PARAMETER_GROUPS["customer_identifier"],
    "policy_topic": PARAMETER_GROUPS["policy_reference"],
    "document_name": PARAMETER_GROUPS["policy_reference"],
    "department_name": PARAMETER_GROUPS["department_identifier"],
    "project_name": PARAMETER_GROUPS["project_identifier"],
    "project_id": PARAMETER_GROUPS["project_identifier"],
    "project_status": PARAMETER_GROUPS["project_status_filter"],
    "task_status": PARAMETER_GROUPS["task_status_filter"],
    "search_query": PARAMETER_GROUPS["document_query"],
    "time_period": PARAMETER_GROUPS["time_period_filter"],
    "start_date": PARAMETER_GROUPS["time_period_filter"],
    "end_date": PARAMETER_GROUPS["time_period_filter"],
    "report_type": PARAMETER_GROUPS["report_specification"],
    "report_format": PARAMETER_GROUPS["report_format_choice"],
    "group_by": PARAMETER_GROUPS["report_specification"],
    "sort_by": PARAMETER_GROUPS["report_specification"],
    "recipient_name": PARAMETER_GROUPS["email_recipient"],
    "recipient_email": PARAMETER_GROUPS["email_recipient"],
}


@dataclass(frozen=True)
class IntentDefinition:
    """Declarative specification for one intent in INTENT_CATALOG."""

    name: IntentName
    description: str
    required_groups: tuple[MissingParameterGroup, ...]
    optional_fields: tuple[EntityFieldName, ...]
    clarification_prompt_hint: str
    broad_listing_allowed: bool = True
    is_supported_intent: bool = True


INTENT_CATALOG: dict[IntentName, IntentDefinition] = {
    IntentName.GET_EMPLOYEE_DETAILS: IntentDefinition(
        name=IntentName.GET_EMPLOYEE_DETAILS,
        description=(
            "Retrieve profile, role, contact, or assignment overview for a specific employee."
        ),
        required_groups=(PARAMETER_GROUPS["employee_identifier"],),
        optional_fields=("department_name",),
        clarification_prompt_hint=(
            "Which employee (name or employee ID) would you like details for?"
        ),
        broad_listing_allowed=False,
    ),
    IntentName.GET_PROJECTS: IntentDefinition(
        name=IntentName.GET_PROJECTS,
        description=(
            "List or filter projects. Broad queries like 'Show all projects' or "
            "'List pending projects' are valid without an employee filter. However, "
            "unresolved references like 'his projects' or 'that employee's projects' "
            "require clarification for employee_name."
        ),
        required_groups=(),
        optional_fields=(
            "employee_name",
            "employee_id",
            "project_name",
            "project_status",
            "department_name",
        ),
        clarification_prompt_hint=(
            "Which employee, project, or status would you like me to filter projects by?"
        ),
        broad_listing_allowed=True,
    ),
    IntentName.GET_TASKS: IntentDefinition(
        name=IntentName.GET_TASKS,
        description=(
            "List or filter tasks. Broad queries like 'Show all tasks' are valid "
            "without mandatory filters. Unresolved references like 'their tasks' or "
            "'tasks for that project' require clarification."
        ),
        required_groups=(),
        optional_fields=("project_name", "employee_name", "employee_id", "task_status"),
        clarification_prompt_hint=(
            "Which project, employee, or task status would you like to view tasks for?"
        ),
        broad_listing_allowed=True,
    ),
    IntentName.GET_CUSTOMER_ACTIVITY: IntentDefinition(
        name=IntentName.GET_CUSTOMER_ACTIVITY,
        description=(
            "Retrieve CRM customer profile information and summarize recent customer activity."
        ),
        required_groups=(PARAMETER_GROUPS["customer_identifier"],),
        optional_fields=("time_period",),
        clarification_prompt_hint=(
            "Which customer (name or customer ID) would you like me to look up?"
        ),
        broad_listing_allowed=False,
    ),
    IntentName.SEARCH_DOCUMENTS: IntentDefinition(
        name=IntentName.SEARCH_DOCUMENTS,
        description=(
            "Search or browse company policies and internal PDF/DOCX documents. Broad "
            "queries like 'Search company documents' or 'List company policies' are "
            "valid without mandatory filters."
        ),
        required_groups=(),
        optional_fields=("policy_topic", "document_name", "search_query"),
        clarification_prompt_hint=(
            "Which policy topic or document would you like me to search?"
        ),
        broad_listing_allowed=True,
    ),
    IntentName.COMPARE_PROJECTS_WITH_POLICY: IntentDefinition(
        name=IntentName.COMPARE_PROJECTS_WITH_POLICY,
        description=(
            "Compare an employee's assigned projects against a company policy "
            "(such as the project allocation policy)."
        ),
        required_groups=(
            PARAMETER_GROUPS["employee_identifier"],
            PARAMETER_GROUPS["policy_reference"],
        ),
        optional_fields=("project_status",),
        clarification_prompt_hint=(
            "Please specify both the employee and the company policy you want to compare."
        ),
        broad_listing_allowed=False,
    ),
    IntentName.GET_DEPARTMENT_INFO: IntentDefinition(
        name=IntentName.GET_DEPARTMENT_INFO,
        description=(
            "Retrieve department details or list company departments. Broad queries like "
            "'Show all departments' or 'List departments' are valid without a filter. "
            "However, unresolved references such as 'that department' or 'their "
            "department' MUST require clarification for department_name."
        ),
        required_groups=(),
        optional_fields=("department_name",),
        clarification_prompt_hint="Which department would you like information about?",
        broad_listing_allowed=True,
    ),
    IntentName.GENERATE_REPORT: IntentDefinition(
        name=IntentName.GENERATE_REPORT,
        description=(
            "Generate a downloadable enterprise report (project_status, delayed_projects, "
            "employee_workload, department_projects, project_completion, budget_utilization, "
            "compliance, weekly_activity, monthly_activity, task_status, or employee_assignments) "
            "in pdf, xlsx, docx, pptx, csv, json, or md format. Default format is pdf when omitted."
        ),
        required_groups=(),
        optional_fields=(
            "report_type",
            "report_format",
            "department_name",
            "employee_name",
            "employee_id",
            "project_name",
            "project_id",
            "project_status",
            "task_status",
            "policy_topic",
            "time_period",
            "start_date",
            "end_date",
            "group_by",
            "sort_by",
        ),
        clarification_prompt_hint=(
            "What report topic or scope would you like to generate (for example: project status, "
            "delayed projects, employee workload, budget utilization, or weekly activity), and in which format?"
        ),
        broad_listing_allowed=True,
    ),
    IntentName.DRAFT_EMAIL: IntentDefinition(
        name=IntentName.DRAFT_EMAIL,
        description="Create a professional email draft for a specified workplace recipient. Never send an email automatically.",
        required_groups=(PARAMETER_GROUPS["email_recipient"],),
        optional_fields=("recipient_name", "recipient_email", "email_subject", "email_purpose", "email_tone", "email_body", "employee_name", "employee_id", "department_name", "project_name", "project_id", "project_status"),
        clarification_prompt_hint="Who should receive the email? Provide a recipient name or email address.",
        broad_listing_allowed=False,
    ),
    IntentName.GENERATE_REPORT_AND_DRAFT_EMAIL: IntentDefinition(
        name=IntentName.GENERATE_REPORT_AND_DRAFT_EMAIL,
        description="Generate a workplace report and attach it to a new email draft.",
        required_groups=(PARAMETER_GROUPS["email_recipient"], PARAMETER_GROUPS["report_specification"]),
        optional_fields=("recipient_name", "recipient_email", "email_subject", "email_purpose", "email_tone", "department_name", "report_format", "project_status"),
        clarification_prompt_hint="Specify the report scope and email recipient.",
        broad_listing_allowed=False,
    ),
    IntentName.LOG_TIMESHEET: IntentDefinition(
        name=IntentName.LOG_TIMESHEET,
        description="Create a new synthetic timesheet entry with project, date, hours, and description.",
        required_groups=(PARAMETER_GROUPS["timesheet_project"], PARAMETER_GROUPS["timesheet_hours"]),
        optional_fields=("project_name", "project_id", "task_id", "hours", "start_time", "end_time", "break_minutes", "work_date", "billable", "work_description"),
        clarification_prompt_hint="Which project and how many hours would you like to log on your timesheet?",
        broad_listing_allowed=False,
    ),
    IntentName.VIEW_TIMESHEETS: IntentDefinition(
        name=IntentName.VIEW_TIMESHEETS,
        description="View session timesheet entries, weekly/monthly totals, billable hours, or pending submissions.",
        required_groups=(),
        optional_fields=("project_name", "project_id", "department_name", "time_period", "start_date", "end_date", "billable", "timesheet_status", "group_by"),
        clarification_prompt_hint="Which time period or project would you like to view timesheets for?",
        broad_listing_allowed=True,
    ),
    IntentName.UPDATE_TIMESHEET: IntentDefinition(
        name=IntentName.UPDATE_TIMESHEET,
        description="Edit or delete an eligible draft or returned timesheet entry.",
        required_groups=(),
        optional_fields=("timesheet_id", "project_name", "project_id", "hours", "start_time", "end_time", "break_minutes", "work_date", "billable", "work_description", "timesheet_action"),
        clarification_prompt_hint="Which timesheet entry and what changes would you like to apply?",
        broad_listing_allowed=False,
    ),
    IntentName.SUBMIT_TIMESHEET: IntentDefinition(
        name=IntentName.SUBMIT_TIMESHEET,
        description="Submit draft or corrected timesheet entries for simulated manager approval.",
        required_groups=(),
        optional_fields=("timesheet_id", "time_period", "start_date", "end_date"),
        clarification_prompt_hint="Which timesheet entry or date range should be submitted?",
        broad_listing_allowed=True,
    ),
    IntentName.APPROVE_TIMESHEET: IntentDefinition(
        name=IntentName.APPROVE_TIMESHEET,
        description="Approve, reject, return for correction, or reopen a timesheet entry (simulated demo approval).",
        required_groups=(),
        optional_fields=("timesheet_id", "timesheet_action", "rejection_reason", "department_name"),
        clarification_prompt_hint="Specify the timesheet entry or approval action (approve, reject, return for correction).",
        broad_listing_allowed=True,
    ),
    IntentName.GENERAL_CONVERSATION: IntentDefinition(
        name=IntentName.GENERAL_CONVERSATION,
        description=(
            "Greetings, polite acknowledgments, or questions about what this assistant "
            "can help with."
        ),
        required_groups=(),
        optional_fields=(),
        clarification_prompt_hint="How can I help you with employees, projects, CRM, or policies?",
        broad_listing_allowed=True,
    ),
    IntentName.AMBIGUOUS: IntentDefinition(
        name=IntentName.AMBIGUOUS,
        description=(
            "The query is genuinely too vague or underspecified to determine a concrete "
            "action (e.g., 'Check John's stuff', 'Compare them', 'Show me that')."
        ),
        required_groups=(),
        optional_fields=(),
        clarification_prompt_hint=(
            "Could you clarify what specific information you are looking for?"
        ),
        broad_listing_allowed=False,
    ),
    IntentName.UNSUPPORTED: IntentDefinition(
        name=IntentName.UNSUPPORTED,
        description=(
            "Requests outside the enterprise assistant's domain or safety boundaries "
            "(e.g., general trivia, weather, poems, shopping, or destructive requests)."
        ),
        required_groups=(),
        optional_fields=(),
        clarification_prompt_hint="",
        broad_listing_allowed=False,
        is_supported_intent=False,
    ),
}

# Startup invariant: IntentName enum and INTENT_CATALOG must never drift apart.
assert set(INTENT_CATALOG.keys()) == set(IntentName), (
    "INTENT_CATALOG keys must exactly match IntentName enum members."
)


def render_catalog_for_prompt() -> str:
    """Format INTENT_CATALOG into deterministic prompt instructions for the LLM."""
    lines: list[str] = []
    for definition in INTENT_CATALOG.values():
        req_text = (
            ", ".join(
                f"{group.parameter_group} ({' or '.join(group.accepted_fields)})"
                for group in definition.required_groups
            )
            or "None"
        )
        opt_text = ", ".join(definition.optional_fields) or "None"
        lines.append(
            f"- {definition.name.value}: {definition.description} | "
            f"Required groups: {req_text} | Optional fields: {opt_text}"
        )
    return "\n".join(lines)
