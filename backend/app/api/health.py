"""Health check API router."""

from datetime import datetime, timezone
import hmac

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import JSONResponse

from app.config import Settings, get_settings
from app.models.health import (
    ComponentStatus,
    DatabaseStatus,
    HealthResponse,
    ReadinessChecks,
    ReadinessResponse,
)

router = APIRouter(tags=["Health"])


@router.get(
    "/health",
    response_model=HealthResponse,
    summary="Health Check",
    description="Verify that the FastAPI backend is running and configuration loaded cleanly.",
)
async def health_check(settings: Settings = Depends(get_settings)) -> HealthResponse:
    """Return service status, version, environment, and current UTC timestamp."""
    return HealthResponse(
        status="ok",
        app_name=settings.app_name,
        version=settings.app_version,
        environment=settings.app_env,
        timestamp=datetime.now(timezone.utc),
    )


def _is_authorized_readiness_request(request: Request, settings: Settings) -> bool:
    """Authorize readiness diagnostics in production via constant-time header check (fail-closed)."""
    if settings.app_env != "production":
        return True
    configured = settings.readiness_diagnostic_token
    if configured is None:
        return False
    expected = configured.get_secret_value().strip()
    if not expected:
        return False
    provided = request.headers.get("x-readiness-token", "").strip()
    if not provided:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


@router.get(
    "/health/ready",
    response_model=ReadinessResponse,
    summary="Readiness Check",
    description=(
        "Verify that required runtime subsystems (guardrails, skill registry, LLM/agent, "
        "and enabled MCP servers) are initialized and ready without exposing diagnostics."
    ),
)
async def readiness_check(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> ReadinessResponse | JSONResponse:
    """Return HTTP 200 when required subsystems are ready, or 503 when degraded."""
    if not _is_authorized_readiness_request(request, settings):
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"detail": "Not found."},
        )

    guardrails_ok = getattr(request.app.state, "guardrails", None) is not None
    registry_ok = getattr(request.app.state, "skill_registry", None) is not None
    agent_ok = getattr(request.app.state, "agent", None) is not None

    mcp_servers: dict[str, ComponentStatus] = {}
    if not settings.mcp_enabled:
        mcp_status: ComponentStatus = "disabled"
        database_status: DatabaseStatus = "disabled"
        mcp_servers = {
            "database_server": "disabled",
            "document_server": "disabled",
            "api_server": "disabled",
        }
    else:
        mcp_manager = getattr(request.app.state, "mcp_client_manager", None)
        if mcp_manager is None:
            mcp_status = "unavailable"
            database_status = "unavailable"
            mcp_servers = {
                "database_server": "unavailable",
                "document_server": "unavailable",
                "api_server": "unavailable" if settings.mcp_api_enabled else "disabled",
            }
        else:
            # 1. Verify DB-backed MCP subprocesses' own ConnectionPools via private MCP probe
            #    (also updates each actor's live .healthy state cleanly).
            database_status = await mcp_manager.check_database_readiness()

            # 2. Separate MCP process/session health from DB pool readiness.
            get_proc = getattr(mcp_manager, "get_process_health", mcp_manager.get_server_health)
            proc_map: dict[str, bool] = get_proc()
            health_map: dict[str, bool] = mcp_manager.get_server_health()

            db_proc_ok = bool(proc_map.get("database_server"))
            doc_proc_ok = bool(proc_map.get("document_server"))
            db_ok = bool(health_map.get("database_server"))
            doc_ok = bool(health_map.get("document_server"))
            mcp_servers["database_server"] = "ok" if db_ok else "unavailable"
            mcp_servers["document_server"] = "ok" if doc_ok else "unavailable"

            if settings.mcp_api_enabled:
                api_proc_ok = bool(proc_map.get("api_server"))
                api_ok = bool(health_map.get("api_server"))
                mcp_servers["api_server"] = "ok" if api_ok else "unavailable"
                mcp_ready = db_proc_ok and doc_proc_ok and api_proc_ok
            else:
                mcp_servers["api_server"] = "disabled"
                mcp_ready = db_proc_ok and doc_proc_ok

            mcp_status = "ok" if mcp_ready else "unavailable"

    all_ready = (
        guardrails_ok
        and registry_ok
        and agent_ok
        and (mcp_status in {"ok", "disabled"})
        and (database_status in {"ok", "disabled"})
    )
    payload = ReadinessResponse(
        status="ready" if all_ready else "not_ready",
        version=settings.app_version,
        environment=settings.app_env,
        timestamp=datetime.now(timezone.utc),
        checks=ReadinessChecks(
            guardrails="ok" if guardrails_ok else "unavailable",
            skill_registry="ok" if registry_ok else "unavailable",
            llm="ok" if agent_ok else "unavailable",
            mcp=mcp_status,
            database=database_status,
            mcp_servers=mcp_servers,
        ),
    )
    if all_ready:
        return payload
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content=payload.model_dump(mode="json"),
    )
