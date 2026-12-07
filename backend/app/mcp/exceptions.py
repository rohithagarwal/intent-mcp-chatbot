"""Normalized domain exceptions for Phase 5 MCP client operations."""


class MCPError(Exception):
    """Base exception for all MCP client, policy, and server failures."""

    def __init__(
        self,
        message: str,
        *,
        server_name: str | None = None,
        tool_name: str | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.server_name = server_name
        self.tool_name = tool_name
        self.retryable = retryable


class MCPConfigurationError(MCPError):
    """Raised when MCP server or client configuration is missing or invalid."""


class MCPConnectionError(MCPError):
    """Raised when an MCP server connection fails, closes, or crashes."""

    def __init__(
        self,
        message: str,
        *,
        server_name: str | None = None,
        tool_name: str | None = None,
    ) -> None:
        super().__init__(
            message,
            server_name=server_name,
            tool_name=tool_name,
            retryable=True,
        )


class MCPToolNotAllowedError(MCPError):
    """Raised when a tool is not allowlisted, violates read/write policy, or lacks permission."""


class MCPToolNotFoundError(MCPError):
    """Raised when an allowlisted tool was not discovered on the target MCP server."""


class MCPToolValidationError(MCPError):
    """Raised when tool arguments fail schema validation prior to invocation."""


class MCPToolTimeoutError(MCPError):
    """Raised when an MCP server tool invocation exceeds its timeout budget."""

    def __init__(
        self,
        message: str,
        *,
        server_name: str | None = None,
        tool_name: str | None = None,
    ) -> None:
        super().__init__(
            message,
            server_name=server_name,
            tool_name=tool_name,
            retryable=True,
        )


class MCPToolExecutionError(MCPError):
    """Raised when an MCP server returns is_error=True or fails tool execution."""


class MCPMalformedResultError(MCPError):
    """Raised when a tool result exceeds size limits or contains invalid structured data."""


class MCPBackpressureError(MCPError):
    """Raised when an MCP actor's bounded pending queue reaches capacity."""

    def __init__(
        self,
        message: str,
        *,
        server_name: str | None = None,
        tool_name: str | None = None,
    ) -> None:
        super().__init__(
            message,
            server_name=server_name,
            tool_name=tool_name,
            retryable=False,
        )
