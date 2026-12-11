"""Session-scoped Timesheet Management API with validation, guardrails, and simulated approvals."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.api.abuse_protection import enforce_rate_limit_only
from app.api.dependencies import get_request_execution_context
from app.config import Settings, get_settings
from app.guardrails.service import GuardrailsService
from app.services.timesheet_service import TimesheetEntryInput, TimesheetService
from app.skills.schemas import ExecutionContext

router = APIRouter(prefix="/api/v1/timesheets", tags=["Timesheet Management"])


class TimesheetSubmitRequest(BaseModel):
    entry_ids: list[str] = Field(min_length=1, max_length=50)
    idempotency_key: str = Field(min_length=4, max_length=128)


class TimesheetDecisionRequest(BaseModel):
    reason: str = Field(default="Requires correction.", min_length=1, max_length=500)


def _service(request: Request) -> TimesheetService:
    service = getattr(request.app.state, "timesheet_service", None)
    if service is None:
        service = TimesheetService()
        request.app.state.timesheet_service = service
    return service


def _authorize(context: ExecutionContext, permission: str = "timesheet:manage") -> None:
    if permission not in context.granted_permissions:
        raise HTTPException(403, f"Permission denied: '{permission}' is required.")


def _principal(context: ExecutionContext, request: Request) -> str:
    if context.principal_id and (
        context.authenticated or request.app.state.settings.app_env not in {"production", "staging"}
    ):
        return context.principal_id
    if request.app.state.settings.app_env in {"production", "staging"}:
        raise HTTPException(401, "Authenticated demo session is required for timesheet operations.")
    return "local-demo"


def _get(service: TimesheetService, entry_id: str, owner: str):
    try:
        return service.get(entry_id, owner)
    except KeyError as exc:
        raise HTTPException(404, "Timesheet entry not found.") from exc


def _public(entry):
    return entry.model_dump(mode="json", exclude={"owner_principal"})


async def _screen_text(request: Request, text: str, context: ExecutionContext) -> str:
    guardrails: GuardrailsService | None = getattr(request.app.state, "guardrails", None)
    if guardrails is None:
        return text
    dec = await guardrails.screen_input(text, context)
    if dec.action == "block":
        raise HTTPException(422, dec.refusal_message or "Timesheet input violates security guardrails.")
    return dec.sanitized_query[:2000] or text[:2000]


@router.post("", status_code=201)
async def create_timesheet_entry(
    payload: TimesheetEntryInput,
    request: Request,
    context: ExecutionContext = Depends(get_request_execution_context),
    settings: Settings = Depends(get_settings),
):
    _authorize(context)
    await enforce_rate_limit_only(request, settings)
    owner = _principal(context, request)
    clean_desc = await _screen_text(request, payload.description, context)
    clean_payload = payload.model_copy(update={"description": clean_desc})
    try:
        created = _service(request).create(clean_payload, owner_principal=owner, actor_principal=owner)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return _public(created)


@router.get("")
async def list_timesheet_entries(
    request: Request,
    project_id: str | None = Query(default=None),
    department: str | None = Query(default=None),
    approval_status: str | None = Query(default=None),
    start_date: str | None = Query(default=None),
    end_date: str | None = Query(default=None),
    billable: bool | None = Query(default=None),
    context: ExecutionContext = Depends(get_request_execution_context),
):
    _authorize(context)
    owner = _principal(context, request)
    try:
        items = _service(request).list(
            owner,
            project_id=project_id,
            department=department,
            approval_status=approval_status,
            start_date=start_date,
            end_date=end_date,
            billable=billable,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return [_public(item) for item in items]


@router.get("/summary")
async def get_timesheet_summary(
    request: Request,
    project_id: str | None = Query(default=None),
    department: str | None = Query(default=None),
    start_date: str | None = Query(default=None),
    end_date: str | None = Query(default=None),
    include_dataset_baseline: bool = Query(default=True),
    context: ExecutionContext = Depends(get_request_execution_context),
):
    _authorize(context)
    owner = _principal(context, request)
    try:
        return _service(request).summarize(
            owner,
            project_id=project_id,
            department=department,
            start_date=start_date,
            end_date=end_date,
            include_dataset_baseline=include_dataset_baseline,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/{entry_id}")
async def get_timesheet_entry(
    entry_id: str,
    request: Request,
    context: ExecutionContext = Depends(get_request_execution_context),
):
    _authorize(context)
    return _public(_get(_service(request), entry_id, _principal(context, request)))


@router.put("/{entry_id}")
async def update_timesheet_entry(
    entry_id: str,
    payload: TimesheetEntryInput,
    request: Request,
    context: ExecutionContext = Depends(get_request_execution_context),
    settings: Settings = Depends(get_settings),
):
    _authorize(context)
    await enforce_rate_limit_only(request, settings)
    owner = _principal(context, request)
    _get(_service(request), entry_id, owner)
    clean_desc = await _screen_text(request, payload.description, context)
    clean_payload = payload.model_copy(update={"description": clean_desc})
    try:
        updated = _service(request).update(entry_id, clean_payload, owner_principal=owner, actor_principal=owner)
    except KeyError as exc:
        raise HTTPException(404, "Timesheet entry not found.") from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return _public(updated)


@router.delete("/{entry_id}", status_code=204)
async def delete_timesheet_entry(
    entry_id: str,
    request: Request,
    context: ExecutionContext = Depends(get_request_execution_context),
    settings: Settings = Depends(get_settings),
):
    _authorize(context)
    await enforce_rate_limit_only(request, settings)
    owner = _principal(context, request)
    try:
        _service(request).delete(entry_id, owner_principal=owner, actor_principal=owner)
    except KeyError as exc:
        raise HTTPException(404, "Timesheet entry not found.") from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/submit")
async def submit_timesheets(
    payload: TimesheetSubmitRequest,
    request: Request,
    context: ExecutionContext = Depends(get_request_execution_context),
    settings: Settings = Depends(get_settings),
):
    _authorize(context)
    await enforce_rate_limit_only(request, settings)
    owner = _principal(context, request)
    try:
        items = _service(request).submit(
            payload.entry_ids,
            owner_principal=owner,
            actor_principal=owner,
            idempotency_key=payload.idempotency_key,
        )
    except KeyError as exc:
        raise HTTPException(404, "Timesheet entry not found.") from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return [_public(item) for item in items]


@router.post("/{entry_id}/approve")
async def approve_timesheet_entry(
    entry_id: str,
    request: Request,
    context: ExecutionContext = Depends(get_request_execution_context),
    settings: Settings = Depends(get_settings),
):
    _authorize(context)
    await enforce_rate_limit_only(request, settings)
    owner = _principal(context, request)
    try:
        item = _service(request).approve(entry_id, owner_principal=owner, actor_principal=owner)
    except KeyError as exc:
        raise HTTPException(404, "Timesheet entry not found.") from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return _public(item)


@router.post("/{entry_id}/reject")
async def reject_timesheet_entry(
    entry_id: str,
    payload: TimesheetDecisionRequest,
    request: Request,
    context: ExecutionContext = Depends(get_request_execution_context),
    settings: Settings = Depends(get_settings),
):
    _authorize(context)
    await enforce_rate_limit_only(request, settings)
    owner = _principal(context, request)
    clean_reason = await _screen_text(request, payload.reason, context)
    try:
        item = _service(request).reject(entry_id, clean_reason, owner_principal=owner, actor_principal=owner)
    except KeyError as exc:
        raise HTTPException(404, "Timesheet entry not found.") from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return _public(item)


@router.post("/{entry_id}/return")
async def return_timesheet_entry(
    entry_id: str,
    payload: TimesheetDecisionRequest,
    request: Request,
    context: ExecutionContext = Depends(get_request_execution_context),
    settings: Settings = Depends(get_settings),
):
    _authorize(context)
    await enforce_rate_limit_only(request, settings)
    owner = _principal(context, request)
    clean_reason = await _screen_text(request, payload.reason, context)
    try:
        item = _service(request).return_for_correction(
            entry_id, clean_reason, owner_principal=owner, actor_principal=owner
        )
    except KeyError as exc:
        raise HTTPException(404, "Timesheet entry not found.") from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return _public(item)


@router.post("/{entry_id}/reopen")
async def reopen_timesheet_entry(
    entry_id: str,
    request: Request,
    context: ExecutionContext = Depends(get_request_execution_context),
    settings: Settings = Depends(get_settings),
):
    _authorize(context)
    await enforce_rate_limit_only(request, settings)
    owner = _principal(context, request)
    try:
        item = _service(request).reopen(entry_id, owner_principal=owner, actor_principal=owner)
    except KeyError as exc:
        raise HTTPException(404, "Timesheet entry not found.") from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return _public(item)


@router.get("/{entry_id}/versions")
async def get_timesheet_versions(
    entry_id: str,
    request: Request,
    context: ExecutionContext = Depends(get_request_execution_context),
):
    _authorize(context)
    owner = _principal(context, request)
    try:
        return [_public(v) for v in _service(request).versions(entry_id, owner)]
    except KeyError as exc:
        raise HTTPException(404, "Timesheet entry not found.") from exc


@router.get("/{entry_id}/audit")
async def get_timesheet_audit(
    entry_id: str,
    request: Request,
    context: ExecutionContext = Depends(get_request_execution_context),
):
    _authorize(context)
    owner = _principal(context, request)
    try:
        return [
            e.model_dump(mode="json", exclude={"owner_principal", "actor_principal"})
            for e in _service(request).audit(entry_id, owner)
        ]
    except KeyError as exc:
        raise HTTPException(404, "Timesheet entry not found.") from exc
