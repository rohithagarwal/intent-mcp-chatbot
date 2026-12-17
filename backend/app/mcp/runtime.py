"""Runtime configuration builders wiring all three Phase 5 MCP servers."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from pydantic import SecretStr

from app.config import Settings
from app.mcp.client import MCPClientManager
from app.mcp.exceptions import MCPConfigurationError
from app.mcp.policy import MCPToolAllowlist, build_default_mcp_allowlist
from app.mcp.schemas import MCPServerConfig

_BACKEND_DIR = Path(__file__).resolve().parents[2]


def build_mcp_server_configs(settings: Settings) -> list[MCPServerConfig]:
    """Validate MCP settings and build isolated configs for active Phase 5 servers."""
    from app.mcp.servers.database_server import validate_database_dsn
    from app.mcp.servers.document_server import validate_docs_root_dir

    # 1. Neon PostgreSQL MCP Server (runtime read-only role only; never admin credentials)
    if settings.mcp_database_url is None:
        raise MCPConfigurationError("MCP_DATABASE_URL is required when MCP is enabled.")

    runtime_dsn = settings.mcp_database_url.get_secret_value()
    try:
        validated_dsn = validate_database_dsn(runtime_dsn)
    except ValueError as exc:
        raise MCPConfigurationError(str(exc)) from exc

    if settings.neon_admin_database_url is not None:
        admin_dsn = settings.neon_admin_database_url.get_secret_value().strip()
        admin_user = (urlparse(admin_dsn).username or "").strip().lower()
        runtime_user = (urlparse(validated_dsn).username or "").strip().lower()
        if admin_dsn == validated_dsn or (admin_user and admin_user == runtime_user):
            raise MCPConfigurationError(
                "MCP_DATABASE_URL must use a restricted role separate from NEON_ADMIN_DATABASE_URL."
            )

    db_env: dict[str, SecretStr] = {
        "MCP_DATABASE_URL": SecretStr(validated_dsn),
        "MCP_DB_STATEMENT_TIMEOUT_MS": SecretStr(str(settings.mcp_db_statement_timeout_ms)),
        "MCP_DB_MAX_ROWS": SecretStr(str(settings.mcp_db_max_rows)),
        "MCP_DB_POOL_MIN_SIZE": SecretStr(str(settings.mcp_db_pool_min_size)),
        "MCP_DB_POOL_MAX_SIZE": SecretStr(str(settings.mcp_db_pool_max_size)),
        "MCP_DB_ACQUIRE_TIMEOUT_SECONDS": SecretStr(
            str(settings.mcp_db_acquire_timeout_seconds)
        ),
    }
    db_config = MCPServerConfig(
        name="database_server",
        command=sys.executable,
        args=("-m", "app.mcp.servers.database_server"),
        cwd=str(_BACKEND_DIR),
        env=db_env,
        startup_timeout_seconds=settings.mcp_startup_timeout_seconds,
        tool_timeout_seconds=settings.mcp_tool_timeout_seconds,
        shutdown_timeout_seconds=5.0,
    )

    configs: list[MCPServerConfig] = [db_config]

    # 2. Optional REST API MCP Server (single approved HTTPS endpoint + SSRF allowlist)
    if settings.mcp_api_enabled:
        from app.mcp.servers.api_server import (
            SSRFValidationError,
            validate_allowed_hosts,
            validate_approved_endpoint,
        )

        if not settings.mcp_api_base_url:
            raise MCPConfigurationError(
                "MCP_API_BASE_URL is required when MCP_API_ENABLED is true."
            )
        try:
            allowed_hosts = validate_allowed_hosts(settings.mcp_api_allowed_hosts)
            validate_approved_endpoint(
                base_url=settings.mcp_api_base_url,
                allowed_hosts=list(allowed_hosts),
                endpoint_path=settings.mcp_api_endpoint_path,
            )
        except (ValueError, SSRFValidationError) as exc:
            raise MCPConfigurationError(str(exc)) from exc

        api_env: dict[str, SecretStr] = {
            "MCP_API_BASE_URL": SecretStr(settings.mcp_api_base_url.strip()),
            "MCP_API_ALLOWED_HOSTS": SecretStr(json.dumps(sorted(allowed_hosts))),
            "MCP_API_ENDPOINT_PATH": SecretStr(settings.mcp_api_endpoint_path.strip()),
            "MCP_API_TIMEOUT_SECONDS": SecretStr(str(settings.mcp_api_timeout_seconds)),
            "MCP_API_MAX_RESPONSE_BYTES": SecretStr(str(settings.mcp_api_max_response_bytes)),
        }
        if settings.mcp_api_auth_token is not None:
            api_env["MCP_API_AUTH_TOKEN"] = settings.mcp_api_auth_token

        api_config = MCPServerConfig(
            name="api_server",
            command=sys.executable,
            args=("-m", "app.mcp.servers.api_server"),
            cwd=str(_BACKEND_DIR),
            env=api_env,
            startup_timeout_seconds=settings.mcp_startup_timeout_seconds,
            tool_timeout_seconds=settings.mcp_tool_timeout_seconds,
            shutdown_timeout_seconds=5.0,
        )
        configs.append(api_config)

    # 3. Document MCP Server (read-only sandboxed repository)
    try:
        resolved_docs_root = validate_docs_root_dir(settings.mcp_docs_root_dir)
    except ValueError as exc:
        raise MCPConfigurationError(str(exc)) from exc

    include_synthetic = settings.resolve_retrieval_include_synthetic()
    vector_active = bool(
        settings.retrieval_semantic_enabled
        and settings.gemini_api_key is not None
        and validated_dsn
    )
    doc_env: dict[str, SecretStr] = {
        "MCP_DOCS_ROOT_DIR": SecretStr(str(resolved_docs_root)),
        "MCP_DOCS_MAX_FILE_BYTES": SecretStr(str(settings.mcp_docs_max_file_bytes)),
        "MCP_DOCS_MAX_EXCERPTS": SecretStr(str(settings.mcp_docs_max_excerpts)),
        "MCP_DOCS_MAX_PAGES": SecretStr(str(settings.mcp_docs_max_pages)),
        "RETRIEVAL_CHUNK_SIZE_CHARS": SecretStr(str(settings.retrieval_chunk_size_chars)),
        "RETRIEVAL_CHUNK_OVERLAP_CHARS": SecretStr(str(settings.retrieval_chunk_overlap_chars)),
        "MCP_DOCS_VECTOR_ENABLED": SecretStr("true" if vector_active else "false"),
        "MCP_DOCS_INCLUDE_SYNTHETIC": SecretStr("true" if include_synthetic else "false"),
        "MCP_DOCS_VECTOR_TOP_K": SecretStr(str(settings.retrieval_vector_candidate_limit)),
        "RETRIEVAL_SEMANTIC_WEIGHT": SecretStr(str(settings.retrieval_semantic_weight)),
        "RETRIEVAL_LEXICAL_WEIGHT": SecretStr(str(settings.retrieval_lexical_weight)),
    }
    if vector_active and settings.gemini_api_key is not None:
        doc_env.update(
            {
                "MCP_DATABASE_URL": SecretStr(validated_dsn),
                "MCP_DB_STATEMENT_TIMEOUT_MS": SecretStr(str(settings.mcp_db_statement_timeout_ms)),
                "MCP_DB_POOL_MIN_SIZE": SecretStr(str(settings.mcp_db_pool_min_size)),
                "MCP_DB_POOL_MAX_SIZE": SecretStr(str(settings.mcp_db_pool_max_size)),
                "MCP_DB_ACQUIRE_TIMEOUT_SECONDS": SecretStr(
                    str(settings.mcp_db_acquire_timeout_seconds)
                ),
                "GEMINI_API_KEY": settings.gemini_api_key,
                "EMBEDDING_MODEL": SecretStr(settings.embedding_model),
                "LLM_TIMEOUT_SECONDS": SecretStr(str(settings.llm_timeout_seconds)),
                "LLM_MAX_RETRIES": SecretStr(str(settings.llm_max_retries)),
                "LLM_RETRY_ON_RATE_LIMIT": SecretStr(
                    "true" if settings.llm_retry_on_rate_limit else "false"
                ),
                "LLM_RETRY_BASE_DELAY_SECONDS": SecretStr(
                    str(settings.llm_retry_base_delay_seconds)
                ),
                "LLM_RETRY_MAX_DELAY_SECONDS": SecretStr(
                    str(settings.llm_retry_max_delay_seconds)
                ),
                "LLM_OPERATION_LIMITER_ENABLED": SecretStr(
                    "true" if settings.llm_operation_limiter_enabled else "false"
                ),
                "LLM_EMBEDDING_RPM": SecretStr(str(settings.llm_embedding_rpm)),
                "MAX_CONCURRENT_LLM_REQUESTS": SecretStr(
                    str(settings.max_concurrent_llm_requests)
                ),
                "GUARDRAILS_FAIL_CLOSED": SecretStr(
                    "true" if settings.guardrails_fail_closed else "false"
                ),
            }
        )
    doc_config = MCPServerConfig(
        name="document_server",
        command=sys.executable,
        args=("-m", "app.mcp.servers.document_server"),
        cwd=str(_BACKEND_DIR),
        env=doc_env,
        startup_timeout_seconds=settings.mcp_startup_timeout_seconds,
        tool_timeout_seconds=settings.mcp_tool_timeout_seconds,
        shutdown_timeout_seconds=5.0,
    )
    configs.append(doc_config)

    return configs


def create_mcp_client_manager(
    settings: Settings,
    *,
    allowlist: MCPToolAllowlist | None = None,
    client_factory: Callable[[MCPServerConfig], Any] | None = None,
) -> MCPClientManager:
    """Create a read-only MCPClientManager managing database_server, api_server, and document_server."""
    configs = build_mcp_server_configs(settings)
    return MCPClientManager(
        servers=configs,
        allowlist=allowlist or build_default_mcp_allowlist(),
        allow_writes=False,
        client_factory=client_factory,
        # Start MCP subprocesses sequentially to avoid CPU contention on low-vCPU cold starts.
        max_concurrent_startups=1,
        max_pending_calls_per_server=settings.mcp_max_pending_calls_per_server,
    )
