"""Email draft API with mandatory human approval, guardrails, rate limiting, and mock-only delivery."""
from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.abuse_protection import enforce_rate_limit_only
from app.api.dependencies import get_request_execution_context
from app.config import Settings, get_settings
from app.guardrails.service import GuardrailsService
from app.reports.storage import ArtifactAccessError, ArtifactNotFoundError
from app.services.email_assistant import EmailAssistantService, EmailDraftInput
from app.skills.schemas import ExecutionContext

router = APIRouter(prefix="/api/v1/email", tags=["Email Assistant"])


def _service(request: Request) -> EmailAssistantService:
    if not getattr(request.app.state, "email_operations_enabled", True):
        raise HTTPException(503, "Production email operations are disabled until durable storage and authenticated ownership are configured.")
    service = getattr(request.app.state, "email_assistant", None)
    if service is None:
        service = EmailAssistantService()
        request.app.state.email_assistant = service
    return service


def _authorize(context: ExecutionContext, permission: str = "email:draft") -> None:
    if permission not in context.granted_permissions:
        raise HTTPException(403, f"Permission denied: '{permission}' is required.")


def _principal(context: ExecutionContext, request: Request) -> str:
    if context.principal_id and (context.authenticated or request.app.state.settings.app_env not in {"production", "staging"}):
        return context.principal_id
    if request.app.state.settings.app_env in {"production", "staging"}:
        raise HTTPException(401, "Authenticated principal is required for email operations.")
    return "local-demo"


def _get(service: EmailAssistantService, draft_id: str, owner: str):
    try:
        return service.get(draft_id, owner)
    except KeyError as exc:
        raise HTTPException(404, "Email draft not found.") from exc


def _public(draft):
    """Return a draft response without the private authenticated principal."""
    return draft.model_dump(mode="json", exclude={"owner_principal"})


def _conflict(fn, *args):
    try:
        return fn(*args)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


async def _screen_draft_payload(
    request: Request,
    payload: EmailDraftInput,
    context: ExecutionContext,
) -> EmailDraftInput:
    """Apply GuardrailsService screening and PII redaction to user-supplied email content."""
    guardrails: GuardrailsService | None = getattr(request.app.state, "guardrails", None)
    if guardrails is None:
        return payload

    subject_dec = await guardrails.screen_input(payload.subject, context)
    if subject_dec.action == "block":
        raise HTTPException(422, subject_dec.refusal_message or "Email subject violates security guardrails.")
    body_dec = await guardrails.screen_input(payload.body, context)
    if body_dec.action == "block":
        raise HTTPException(422, body_dec.refusal_message or "Email body violates security guardrails.")

    return payload.model_copy(
        update={
            "subject": subject_dec.sanitized_query[:200] or "Workplace update",
            "body": body_dec.sanitized_query[:20000] or "Workplace update",
        }
    )


def _validate_attachments(request: Request, attachment_ids: list[str], context: ExecutionContext, owner: str) -> None:
    if not attachment_ids:
        return
    if "reports:generate" not in context.granted_permissions:
        raise HTTPException(403, "Permission denied: 'reports:generate' is required for report attachments.")
    store = getattr(request.app.state, "artifact_store", None)
    if store is None:
        raise HTTPException(503, "Report artifact storage is unavailable.")
    for artifact_id in attachment_ids:
        try:
            metadata, raw = store.read_artifact_bytes(artifact_id, owner_principal=owner)
        except ArtifactNotFoundError as exc:
            raise HTTPException(404, "Requested report attachment was not found.") from exc
        except ArtifactAccessError as exc:
            raise HTTPException(403, "Report attachment access was denied.") from exc
        if metadata.report_format not in ("pdf", "xlsx") or metadata.size_bytes > 10_000_000 or len(raw) != metadata.size_bytes:
            raise HTTPException(422, "Only verified PDF or Excel attachments up to 10 MB are supported.")


@router.post("/drafts", status_code=201)
async def create_draft(
    payload: EmailDraftInput,
    request: Request,
    settings: Settings = Depends(get_settings),
    context: ExecutionContext = Depends(get_request_execution_context),
):
    await enforce_rate_limit_only(request, settings)
    _authorize(context)
    owner = _principal(context, request)
    _validate_attachments(request, payload.attachments, context, owner)
    safe_payload = await _screen_draft_payload(request, payload, context)
    return _public(_service(request).create(safe_payload, owner))


@router.get("/drafts")
async def list_drafts(
    request: Request,
    settings: Settings = Depends(get_settings),
    context: ExecutionContext = Depends(get_request_execution_context),
):
    await enforce_rate_limit_only(request, settings)
    _authorize(context)
    return [_public(d) for d in _service(request).list(_principal(context, request))]


@router.get("/drafts/{draft_id}")
async def get_draft(
    draft_id: str,
    request: Request,
    settings: Settings = Depends(get_settings),
    context: ExecutionContext = Depends(get_request_execution_context),
):
    await enforce_rate_limit_only(request, settings)
    _authorize(context)
    return _public(_get(_service(request), draft_id, _principal(context, request)))


@router.get("/drafts/{draft_id}/versions")
async def get_draft_versions(
    draft_id: str,
    request: Request,
    settings: Settings = Depends(get_settings),
    context: ExecutionContext = Depends(get_request_execution_context),
):
    await enforce_rate_limit_only(request, settings)
    _authorize(context)
    owner = _principal(context, request)
    try:
        items = _service(request).versions(draft_id, owner)
    except KeyError as exc:
        raise HTTPException(404, "Email draft not found.") from exc
    return [_public(d) for d in items]


@router.get("/drafts/{draft_id}/audit")
async def get_draft_audit(
    draft_id: str,
    request: Request,
    settings: Settings = Depends(get_settings),
    context: ExecutionContext = Depends(get_request_execution_context),
):
    await enforce_rate_limit_only(request, settings)
    _authorize(context)
    owner = _principal(context, request)
    try:
        items = _service(request).audit(draft_id, owner)
    except KeyError as exc:
        raise HTTPException(404, "Email draft not found.") from exc
    return [
        {k: v for k, v in item.items() if k not in {"owner_principal", "actor_principal"}}
        for item in items
    ]


@router.put("/drafts/{draft_id}")
async def edit_draft(
    draft_id: str,
    payload: EmailDraftInput,
    request: Request,
    settings: Settings = Depends(get_settings),
    context: ExecutionContext = Depends(get_request_execution_context),
):
    await enforce_rate_limit_only(request, settings)
    _authorize(context)
    service = _service(request)
    owner = _principal(context, request)
    _get(service, draft_id, owner)
    _validate_attachments(request, payload.attachments, context, owner)
    safe_payload = await _screen_draft_payload(request, payload, context)
    return _public(_conflict(service.edit, draft_id, safe_payload, owner))


@router.post("/drafts/{draft_id}/approve")
async def approve_draft(
    draft_id: str,
    request: Request,
    settings: Settings = Depends(get_settings),
    context: ExecutionContext = Depends(get_request_execution_context),
):
    await enforce_rate_limit_only(request, settings)
    _authorize(context, "email:approve")
    service = _service(request)
    owner = _principal(context, request)
    draft = _get(service, draft_id, owner)
    _validate_attachments(request, draft.attachments, context, owner)
    return _public(_conflict(service.approve, draft_id, owner, owner))


@router.post("/drafts/{draft_id}/send")
async def send_draft(
    draft_id: str,
    request: Request,
    idempotency_key: str,
    settings: Settings = Depends(get_settings),
    context: ExecutionContext = Depends(get_request_execution_context),
):
    await enforce_rate_limit_only(request, settings)
    _authorize(context, "email:send")
    service = _service(request)
    owner = _principal(context, request)
    draft = _get(service, draft_id, owner)
    _validate_attachments(request, draft.attachments, context, owner)
    return _public(_conflict(service.send, draft_id, idempotency_key, owner, owner))


@router.post("/drafts/{draft_id}/cancel")
async def cancel_draft(
    draft_id: str,
    request: Request,
    settings: Settings = Depends(get_settings),
    context: ExecutionContext = Depends(get_request_execution_context),
):
    await enforce_rate_limit_only(request, settings)
    _authorize(context, "email:draft")
    service = _service(request)
    owner = _principal(context, request)
    _get(service, draft_id, owner)
    return _public(_conflict(service.cancel, draft_id, owner, owner))


@router.delete("/drafts/{draft_id}", status_code=204)
async def delete_draft(
    draft_id: str,
    request: Request,
    settings: Settings = Depends(get_settings),
    context: ExecutionContext = Depends(get_request_execution_context),
):
    await enforce_rate_limit_only(request, settings)
    _authorize(context)
    service = _service(request)
    owner = _principal(context, request)
    _get(service, draft_id, owner)
    _conflict(service.delete, draft_id, owner, owner)
    return None


@router.get("/sent")
async def sent_history(
    request: Request,
    settings: Settings = Depends(get_settings),
    context: ExecutionContext = Depends(get_request_execution_context),
):
    await enforce_rate_limit_only(request, settings)
    _authorize(context, "email:draft")
    return [
        {key: value for key, value in item.items() if key != "owner_principal"}
        for item in _service(request).history(_principal(context, request))
    ]
