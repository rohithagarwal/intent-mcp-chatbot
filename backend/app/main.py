"""FastAPI application entrypoint and factory."""

import asyncio
from contextlib import asynccontextmanager
import ipaddress
from pathlib import Path
import time
import uuid
from typing import Any, AsyncIterator, Callable

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
import boto3
from botocore.config import Config as BotoConfig

from app.agent.executor import SkillExecutor
from app.agent.orchestrator import SkillBasedAgent
from app.api.abuse_protection import (
    GlobalQuotaLimiter,
    InMemoryRateLimiter,
    TurnstileVerifier,
    parse_trusted_networks,
)
from app.api.agent import router as agent_router
from app.api.health import router as health_router
from app.api.intent import router as intent_router
from app.api.llm import router as llm_router
from app.api.reports import router as reports_router
from app.api.email import router as email_router
from app.api.session import router as session_router
from app.api.timesheets import router as timesheets_router
from app.config import Settings, get_settings
from app.guardrails.pii import PIIRedactor
from app.guardrails.service import create_guardrails_service
from app.llm.exceptions import LLMConfigurationError
from app.llm.factory import create_llm_provider
from app.mcp.client import MCPClientManager
from app.mcp.exceptions import MCPConfigurationError
from app.mcp.runtime import create_mcp_client_manager
from app.middleware import (
    RequestContextAndSecurityMiddleware,
    StreamingBodyLimitMiddleware,
    UnhandledExceptionSanitizerMiddleware,
    _is_trusted_https_request,
    apply_security_headers,
)
from app.reports.storage import SecureArtifactStore
from app.services.intent_service import IntentService
from app.services.email_assistant import EmailAssistantService
from app.services.llm_service import LLMService
from app.services.timesheet_service import TimesheetService
from app.skills.api_skill import APISkill
from app.skills.business_skill import BusinessSkill
from app.skills.database_skill import DatabaseSkill
from app.skills.document_skill import DocumentSkill
from app.skills.email_skill import EmailAssistantSkill
from app.skills.report_skill import ReportGenerationSkill
from app.skills.timesheet_skill import TimesheetSkill
from app.skills.providers.mcp import (
    MCPAPIDataProvider,
    MCPDatabaseDataProvider,
    MCPDocumentDataProvider,
)
from app.skills.providers.synthetic import (
    SyntheticAPIDataProvider,
    SyntheticDatabaseDataProvider,
    SyntheticDocumentDataProvider,
)
from app.skills.registry import SkillRegistry
from app.utils.logging import (
    configure_logging,
    get_logger,
    get_request_id,
    reset_log_redactors,
    set_log_redactors,
)


def build_default_skill_registry(
    settings: Settings | None = None,
    *,
    mcp_client_manager: MCPClientManager | None = None,
    artifact_store: SecureArtifactStore | None = None,
    pii_redactor: PIIRedactor | None = None,
    email_service: EmailAssistantService | None = None,
    timesheet_service: TimesheetService | None = None,
) -> SkillRegistry:
    """Register Phase 4 skills, apply trusted enable/disable config, and validate all."""
    if mcp_client_manager is not None:
        db_provider: Any = MCPDatabaseDataProvider(mcp_client_manager)
        api_provider: Any = MCPAPIDataProvider(mcp_client_manager)
        doc_provider: Any = MCPDocumentDataProvider(mcp_client_manager)
    else:
        db_provider = SyntheticDatabaseDataProvider()
        api_provider = SyntheticAPIDataProvider()
        doc_provider = SyntheticDocumentDataProvider()

    doc_include_synth = (
        settings.resolve_retrieval_include_synthetic() if settings is not None else None
    )
    doc_top_k = settings.mcp_docs_max_excerpts if settings is not None else None
    resolved_store = artifact_store or SecureArtifactStore(
        root_dir=settings.reports_artifact_dir if settings is not None else None,
        max_artifacts=settings.reports_max_artifacts if settings is not None else 200,
        ttl_seconds=settings.reports_ttl_seconds if settings is not None else 3600.0,
    )
    registry = SkillRegistry()
    registry.register(DatabaseSkill(provider=db_provider))
    registry.register(APISkill(provider=api_provider))
    registry.register(
        DocumentSkill(
            provider=doc_provider,
            include_synthetic=doc_include_synth,
            top_k=doc_top_k,
        )
    )
    registry.register(BusinessSkill())
    registry.register(
        ReportGenerationSkill(
            artifact_store=resolved_store,
            pii_redactor=pii_redactor,
            require_authenticated_principal=bool(
                settings and settings.app_env in {"production", "staging"}
            ),
        )
    )
    production_email_disabled = bool(settings and settings.app_env == "production" and not settings.email_production_enabled)
    resolved_email_service = email_service
    if resolved_email_service is None and not production_email_disabled:
        resolved_email_service = EmailAssistantService()
    registry.register(EmailAssistantSkill(
        resolved_email_service,
        artifact_store=resolved_store,
        require_authenticated_principal=bool(settings and settings.app_env in {"production", "staging"}),
        enabled=not (settings and settings.app_env == "production") or settings.email_production_enabled,
    ))
    production_timesheet_disabled = bool(
        settings
        and settings.app_env == "production"
        and not settings.email_production_enabled
        and not settings.email_database_url
    )
    resolved_timesheet_service = timesheet_service
    if resolved_timesheet_service is None and not production_timesheet_disabled:
        resolved_timesheet_service = TimesheetService()
    registry.register(TimesheetSkill(
        resolved_timesheet_service,
        enabled=not production_timesheet_disabled,
    ))
    disabled_skills = list(settings.skills_disabled) if settings is not None else []
    if mcp_client_manager is not None:
        api_disabled_by_config = (
            settings is not None
            and settings.mcp_enabled
            and not settings.mcp_api_enabled
        )
        has_api_server = "api_server" in mcp_client_manager.get_process_health()
        if (api_disabled_by_config or not has_api_server) and "api" not in disabled_skills:
            disabled_skills.append("api")

    if settings is not None or disabled_skills:
        registry.apply_configuration(
            enabled_skills=settings.skills_enabled if settings is not None else None,
            disabled_skills=disabled_skills,
        )
    registry.validate_all()
    return registry


def _create_artifact_store(settings: Settings) -> SecureArtifactStore:
    """Create the private durable S3 adapter when its complete configuration exists."""
    values = (
        settings.email_artifact_bucket,
        settings.aws_access_key_id,
        settings.aws_secret_access_key,
        settings.aws_endpoint_url_s3,
        settings.aws_region,
    )
    if any(values) and not all(values):
        raise RuntimeError("Neon artifact storage settings are incomplete.")
    client = None
    if all(values):
        client = boto3.client(
            "s3",
            endpoint_url=settings.aws_endpoint_url_s3.strip(),
            region_name=settings.aws_region.strip(),
            aws_access_key_id=settings.aws_access_key_id.get_secret_value().strip(),
            aws_secret_access_key=settings.aws_secret_access_key.get_secret_value().strip(),
            config=BotoConfig(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
            ),
        )
    return SecureArtifactStore(
        root_dir=settings.reports_artifact_dir,
        max_artifacts=settings.reports_max_artifacts,
        ttl_seconds=settings.reports_ttl_seconds,
        s3_client=client,
        s3_bucket=settings.email_artifact_bucket if client is not None else None,
    )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Initialize and cleanly close shared application and MCP resources across app lifespan."""
    settings: Settings = app.state.settings
    bootstrap_guardrails = create_guardrails_service(settings)
    set_log_redactors(
        secret_scanner=bootstrap_guardrails.secret_scanner,
        pii_redactor=bootstrap_guardrails.pii_redactor,
    )
    logger = get_logger("app.lifecycle")
    logger.info(
        "Application starting up",
        extra={
            "app_name": settings.app_name,
            "version": settings.app_version,
            "environment": settings.app_env,
        },
    )

    has_partial_mcp_urls = (
        settings.mcp_database_url is not None
        or bool(settings.mcp_api_base_url)
        or settings.mcp_api_enabled
    )
    if settings.app_env == "production" and not settings.mcp_enabled:
        if has_partial_mcp_urls:
            raise MCPConfigurationError(
                "MCP_ENABLED must be true in production when MCP_DATABASE_URL or MCP_API_BASE_URL is configured."
            )
        if not settings.allow_synthetic_providers_in_production:
            raise MCPConfigurationError(
                "Production requires MCP_ENABLED=true unless ALLOW_SYNTHETIC_PROVIDERS_IN_PRODUCTION=true is explicitly set."
            )

    provider_mode = "mcp" if settings.mcp_enabled else "synthetic"
    if settings.app_env == "production" and not settings.mcp_enabled:
        logger.warning(
            "Production running with synthetic providers because MCP_ENABLED is false",
            extra={
                "provider_mode": provider_mode,
                "environment": settings.app_env,
                "mcp_enabled": settings.mcp_enabled,
            },
        )
    else:
        logger.info(
            "Skill data provider mode selected",
            extra={
                "provider_mode": provider_mode,
                "environment": settings.app_env,
                "mcp_enabled": settings.mcp_enabled,
            },
        )

    app.state.mcp_client_manager = None
    app.state.skill_registry = None
    app.state.artifact_store = _create_artifact_store(settings)
    email_db = settings.email_database_path or str(Path(__file__).resolve().parents[1] / "data" / "email_assistant.sqlite3")
    email_db_url = settings.email_database_url.get_secret_value() if settings.email_database_url else None
    if settings.app_env == "production" and not settings.email_production_enabled:
        # No local/ephemeral production fallback: email paths are disabled below.
        app.state.email_assistant = None
    else:
        app.state.email_assistant = EmailAssistantService(email_db, database_url=email_db_url)
    if settings.app_env == "production" and not settings.email_production_enabled and not email_db_url:
        app.state.timesheet_service = None
    else:
        app.state.timesheet_service = TimesheetService(email_db, database_url=email_db_url)
    app.state.email_operations_enabled = (
        settings.app_env != "production" or settings.email_production_enabled
    )
    app.state.guardrails = None
    app.state.llm_service = None
    app.state.intent_service = None
    app.state.agent = None
    trusted_networks = parse_trusted_networks(settings.trusted_proxy_ips)
    app.state.trusted_proxy_networks = trusted_networks
    if settings.rate_limit_enabled and settings.app_env == "production" and not trusted_networks:
        logger.warning(
            "RATE_LIMIT_ENABLED is true in production without TRUSTED_PROXY_IPS; behind a reverse proxy all clients may share one proxy IP bucket"
        )
    app.state.rate_limiter = (
        InMemoryRateLimiter(
            requests_per_minute=settings.rate_limit_requests_per_minute,
            burst=settings.rate_limit_burst,
        )
        if settings.rate_limit_enabled
        else None
    )
    app.state.global_rate_limiter = (
        GlobalQuotaLimiter(
            max_requests_per_minute=settings.global_rate_limit_rpm,
            daily_request_limit=settings.global_daily_request_limit,
        )
        if settings.global_rate_limit_enabled
        else None
    )
    app.state.turnstile_verifier = (
        TurnstileVerifier(
            secret_key=settings.turnstile_secret_key.get_secret_value(),
            siteverify_url=settings.turnstile_siteverify_url,
            timeout_seconds=settings.turnstile_timeout_seconds,
            allowed_hostnames=tuple(settings.turnstile_allowed_hostnames),
            expected_action=settings.turnstile_expected_action,
            max_concurrent_verifications=settings.turnstile_max_concurrent_verifications,
            transport=getattr(app.state, "turnstile_http_transport", None),
        )
        if settings.turnstile_enabled and settings.turnstile_secret_key is not None
        else None
    )
    app.state.agent_concurrency_semaphore = asyncio.Semaphore(
        settings.max_concurrent_agent_requests
    )
    app.state.intent_concurrency_semaphore = asyncio.Semaphore(
        settings.max_concurrent_intent_requests
    )

    mcp_manager: MCPClientManager | None = None
    try:
        if settings.mcp_enabled:
            mcp_client_factory = getattr(app.state, "mcp_client_factory", None)
            mcp_manager = create_mcp_client_manager(settings, client_factory=mcp_client_factory)
            await mcp_manager.startup()
            app.state.mcp_client_manager = mcp_manager

            logger.info(
                "MCP client manager started",
                extra={
                    "server_health": mcp_manager.get_server_health(),
                },
            )

        skill_registry = build_default_skill_registry(
            settings,
            mcp_client_manager=mcp_manager,
            artifact_store=app.state.artifact_store,
            pii_redactor=bootstrap_guardrails.pii_redactor,
            email_service=app.state.email_assistant,
            timesheet_service=app.state.timesheet_service,
        )
        app.state.skill_registry = skill_registry
        try:
            provider = create_llm_provider(settings)
            llm_service = LLMService(provider=provider, settings=settings)
            intent_service = IntentService(llm_service=llm_service, settings=settings)
            guardrails_service = create_guardrails_service(settings, llm_service=llm_service)
            set_log_redactors(
                secret_scanner=guardrails_service.secret_scanner,
                pii_redactor=guardrails_service.pii_redactor,
            )
            executor = SkillExecutor(
                skill_registry,
                guardrails=guardrails_service,
                settings=settings,
                require_guardrails=(settings.app_env == "production"),
            )
            app.state.guardrails = guardrails_service
            app.state.llm_service = llm_service
            app.state.intent_service = intent_service
            app.state.agent = SkillBasedAgent(
                intent_service=intent_service,
                llm_service=llm_service,
                registry=skill_registry,
                settings=settings,
                executor=executor,
                guardrails=guardrails_service,
            )
            logger.info(
                "LLM service initialized",
                extra={
                    "provider": provider.provider_name,
                    "model": settings.llm_model,
                },
            )
        except LLMConfigurationError as exc:
            guardrails_service = create_guardrails_service(settings)
            set_log_redactors(
                secret_scanner=guardrails_service.secret_scanner,
                pii_redactor=guardrails_service.pii_redactor,
            )
            app.state.guardrails = guardrails_service
            logger.warning(
                "LLM service not initialized at startup",
                extra={
                    "provider": settings.llm_provider,
                    "reason": exc.message,
                },
            )

        yield
    finally:
        app.state.agent = None
        app.state.guardrails = None
        app.state.intent_service = None
        app.state.agent_concurrency_semaphore = None
        app.state.intent_concurrency_semaphore = None
        app.state.rate_limiter = None
        app.state.global_rate_limiter = None
        reset_log_redactors()

        turnstile_ref: TurnstileVerifier | None = getattr(app.state, "turnstile_verifier", None)
        if turnstile_ref is not None:
            try:
                await turnstile_ref.aclose()
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "Error closing Turnstile verifier during shutdown",
                    extra={"error": type(exc).__name__},
                )
            finally:
                app.state.turnstile_verifier = None

        mcp_ref: MCPClientManager | None = getattr(app.state, "mcp_client_manager", None) or mcp_manager
        if mcp_ref is not None:
            try:
                await mcp_ref.shutdown()
                logger.info("MCP client manager closed")
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "Error closing MCP client manager during shutdown",
                    extra={"error": type(exc).__name__},
                )
            finally:
                app.state.mcp_client_manager = None

        llm_service_ref: LLMService | None = getattr(app.state, "llm_service", None)
        if llm_service_ref is not None:
            try:
                await llm_service_ref.aclose()
                logger.info("LLM service closed")
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "Error closing LLM service during shutdown",
                    extra={"error": type(exc).__name__},
                )
            finally:
                app.state.llm_service = None
        email_service_ref: EmailAssistantService | None = getattr(app.state, "email_assistant", None)
        if email_service_ref is not None:
            try:
                email_service_ref.close()
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "Error closing email persistence connection during shutdown",
                    extra={"error": type(exc).__name__},
                )
        timesheet_service_ref: TimesheetService | None = getattr(app.state, "timesheet_service", None)
        if timesheet_service_ref is not None:
            try:
                timesheet_service_ref.close()
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "Error closing timesheet persistence connection during shutdown",
                    extra={"error": type(exc).__name__},
                )
        logger.info("Application shutting down")


def create_app(
    settings: Settings | None = None,
    *,
    mcp_client_factory: Callable[[Any], Any] | None = None,
) -> FastAPI:
    """Build and configure the FastAPI application instance."""
    resolved_settings = settings or get_settings()
    configure_logging(resolved_settings.log_level)
    early_guardrails = create_guardrails_service(resolved_settings)
    set_log_redactors(
        secret_scanner=early_guardrails.secret_scanner,
        pii_redactor=early_guardrails.pii_redactor,
    )

    enable_docs = (
        resolved_settings.app_env != "production"
        or resolved_settings.expose_docs_in_production
    )
    application = FastAPI(
        title=resolved_settings.app_name,
        version=resolved_settings.app_version,
        description=(
            "Intent-Based AI Chatbot backend powered by a custom Skill-Based Agent, "
            "Model Context Protocol (MCP) servers, and layered guardrails."
        ),
        debug=resolved_settings.debug,
        lifespan=lifespan,
        max_body_size=None,
        docs_url="/docs" if enable_docs else None,
        redoc_url="/redoc" if enable_docs else None,
        openapi_url="/openapi.json" if enable_docs else None,
    )
    application.state.settings = resolved_settings
    application.state.mcp_client_factory = mcp_client_factory
    application.dependency_overrides[get_settings] = lambda: resolved_settings

    # ServerErrorMiddleware backstop if anything outside user_middleware raises.
    error_logger = get_logger("app.errors")
    trusted_networks = tuple(
        ipaddress.ip_network(entry, strict=False)
        for entry in resolved_settings.trusted_proxy_ips
    )

    @application.exception_handler(Exception)
    async def global_server_error_handler(request: Request, exc: Exception) -> JSONResponse:
        del exc
        req_id = get_request_id() or str(uuid.uuid4())
        error_logger.error(
            "Unhandled top-level server error",
            extra={"method": request.method, "path": request.url.path},
            exc_info=True,
        )
        resp = JSONResponse(
            status_code=500,
            content={"detail": "An internal server error occurred."},
        )
        apply_security_headers(
            resp.headers,
            path=request.url.path,
            request_id=req_id,
            is_production=(resolved_settings.app_env == "production"),
            is_trusted_https=_is_trusted_https_request(
                request.scope,
                settings=resolved_settings,
                trusted_networks=trusted_networks,
            ),
            hsts_include_subdomains=resolved_settings.hsts_include_subdomains,
        )
        return resp

    # Starlette wraps user_middleware in reverse addition order (last added = outermost).
    # Desired runtime order (outer -> inner):
    #   RequestContextAndSecurityMiddleware
    #     -> CORSMiddleware (with expose_headers=["X-Request-ID"])
    #       -> StreamingBodyLimitMiddleware
    #         -> UnhandledExceptionSanitizerMiddleware
    #           -> ExceptionMiddleware -> APIRouter
    application.add_middleware(UnhandledExceptionSanitizerMiddleware)
    application.add_middleware(
        StreamingBodyLimitMiddleware,
        max_body_size=resolved_settings.max_request_body_bytes,
    )
    application.add_middleware(
        CORSMiddleware,
        allow_origins=resolved_settings.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Request-ID", "X-Turnstile-Token"],
        expose_headers=["X-Request-ID", "Content-Disposition", "X-Artifact-SHA256"],
        max_age=600,
    )
    application.add_middleware(
        RequestContextAndSecurityMiddleware,
        settings=resolved_settings,
    )

    application.include_router(health_router)
    if (
        resolved_settings.app_env != "production"
        or resolved_settings.expose_intent_detect_in_production
    ):
        application.include_router(intent_router)
    application.include_router(agent_router)
    application.include_router(reports_router)
    application.include_router(email_router)
    application.include_router(timesheets_router)
    application.include_router(session_router)
    if resolved_settings.app_env == "development":
        application.include_router(llm_router)
    return application


app = create_app()
