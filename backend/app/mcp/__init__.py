"""Model Context Protocol (MCP) client infrastructure, allowlist policy, and schemas."""

from app.mcp.client import MCPClientManager
from app.mcp.exceptions import (
    MCPBackpressureError,
    MCPConfigurationError,
    MCPConnectionError,
    MCPError,
    MCPMalformedResultError,
    MCPToolExecutionError,
    MCPToolNotAllowedError,
    MCPToolNotFoundError,
    MCPToolTimeoutError,
    MCPToolValidationError,
)
from app.mcp.policy import MCPToolAllowlist, build_default_mcp_allowlist
from app.mcp.schemas import (
    MCPCallResult,
    MCPServerConfig,
    MCPToolDescriptor,
    MCPToolPolicyEntry,
)


def __getattr__(name: str) -> object:
    """Lazily expose runtime builders so server submodules run cleanly with `python -m`."""
    if name in {"build_mcp_server_configs", "create_mcp_client_manager"}:
        from app.mcp import runtime

        return getattr(runtime, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

__all__ = [
    "MCPBackpressureError",
    "MCPCallResult",
    "MCPClientManager",
    "MCPConfigurationError",
    "MCPConnectionError",
    "MCPError",
    "MCPMalformedResultError",
    "MCPServerConfig",
    "MCPToolAllowlist",
    "MCPToolDescriptor",
    "MCPToolExecutionError",
    "MCPToolNotAllowedError",
    "MCPToolNotFoundError",
    "MCPToolPolicyEntry",
    "MCPToolTimeoutError",
    "MCPToolValidationError",
    "build_default_mcp_allowlist",
    "build_mcp_server_configs",
    "create_mcp_client_manager",
]
