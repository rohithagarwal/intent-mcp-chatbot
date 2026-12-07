"""Pydantic schemas for service health endpoints."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class HealthResponse(BaseModel):
    """Standard health check payload returned by GET /health."""

    status: Literal["ok"] = Field(default="ok", description="Overall service health state.")
    app_name: str = Field(description="Configured application display name.")
    version: str = Field(description="Application semantic version.")
    environment: str = Field(description="Active runtime environment.")
    timestamp: datetime = Field(description="Current UTC timestamp.")


ComponentStatus = Literal["ok", "unavailable", "disabled"]
DatabaseStatus = Literal["ok", "not_ready", "unavailable", "disabled"]


class ReadinessChecks(BaseModel):
    """Sanitized dependency readiness statuses (never containing URLs, hosts, or secrets)."""

    guardrails: Literal["ok", "unavailable"]
    skill_registry: Literal["ok", "unavailable"]
    llm: Literal["ok", "unavailable"]
    mcp: Literal["ok", "unavailable", "disabled"]
    database: DatabaseStatus
    mcp_servers: dict[str, ComponentStatus] = Field(default_factory=dict)


class ReadinessResponse(BaseModel):
    """Sanitized readiness payload returned by GET /health/ready."""

    status: Literal["ready", "not_ready"]
    version: str
    environment: str
    timestamp: datetime
    checks: ReadinessChecks
