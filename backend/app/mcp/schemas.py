"""Pydantic schemas for MCP server configs, allowlist entries, and tool results."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator


class MCPServerConfig(BaseModel):
    """Configuration for launching and managing one stdio MCP server subprocess."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_-]{1,63}$")
    command: str = Field(min_length=1)
    args: tuple[str, ...] = ()
    env: dict[str, SecretStr] = Field(default_factory=dict, repr=False)
    cwd: str | None = None
    startup_timeout_seconds: float = Field(default=10.0, gt=0.0, le=60.0)
    tool_timeout_seconds: float = Field(default=10.0, gt=0.0, le=120.0)
    shutdown_timeout_seconds: float = Field(default=5.0, gt=0.0, le=15.0)

    @field_validator("name", mode="before")
    @classmethod
    def normalize_server_name(cls, value: str) -> str:
        """Normalize server identifiers to lowercase."""
        if isinstance(value, str):
            return value.strip().lower()
        return value

    def resolve_subprocess_env(self) -> dict[str, str]:
        """Materialize isolated subprocess environment variables only at launch time."""
        return {key: secret.get_secret_value() for key, secret in self.env.items()}


class MCPToolPolicyEntry(BaseModel):
    """Explicit allowlist policy entry authorizing one tool on one MCP server."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    server_name: str = Field(min_length=1, max_length=64)
    tool_name: str = Field(min_length=1, max_length=128)
    access_mode: Literal["read", "write"]
    required_permission: str = Field(min_length=1, max_length=64)
    max_payload_bytes: int = Field(default=262_144, ge=1024, le=5_242_880)

    @field_validator("server_name", mode="before")
    @classmethod
    def normalize_server_name(cls, value: str) -> str:
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("tool_name", "required_permission")
    @classmethod
    def reject_wildcards_and_blanks(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped or "*" in stripped:
            raise ValueError("Tool names and permissions must be explicit and non-blank.")
        return stripped


class MCPToolDescriptor(BaseModel):
    """Normalized metadata for a tool discovered from an MCP server."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    server_name: str
    name: str
    description: str = ""
    input_schema: dict[str, Any] = Field(default_factory=dict)


class MCPCallResult(BaseModel):
    """Validated structured response returned by MCPClientManager.call_tool()."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    server_name: str
    tool_name: str
    access_mode: Literal["read", "write"]
    data: dict[str, Any]
    latency_ms: float = 0.0
