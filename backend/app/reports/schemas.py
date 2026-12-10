"""Pydantic contracts for multi-format report bundles and downloadable artifact metadata."""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

SUPPORTED_REPORT_FORMATS = ("pdf", "xlsx", "docx", "pptx", "csv", "json", "md")
ReportFormat = Literal["pdf", "xlsx", "docx", "pptx", "csv", "json", "md"]

SUPPORTED_REPORT_TYPES = (
    "project_status",
    "delayed_projects",
    "employee_workload",
    "department_projects",
    "project_completion",
    "budget_utilization",
    "compliance",
    "weekly_activity",
    "monthly_activity",
    "task_status",
    "employee_assignments",
)

ARTIFACT_ID_RE = re.compile(r"^rep_[A-Za-z0-9_-]{20,48}$")


class ReportDataBundle(BaseModel):
    """Normalized, verified analytical dataset consumed deterministically by formatters."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    subtitle: str = Field(min_length=1, max_length=300)
    report_type: str = Field(min_length=1, max_length=64)
    generated_at: str = Field(min_length=1, max_length=64)
    filters_applied: dict[str, Any] = Field(default_factory=dict)
    summary_metrics: dict[str, Any] = Field(default_factory=dict)
    columns: list[str] = Field(min_length=1)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    secondary_title: str | None = None
    secondary_columns: list[str] = Field(default_factory=list)
    secondary_rows: list[dict[str, Any]] = Field(default_factory=list)
    policy_notes: list[str] = Field(default_factory=list)
    citations: list[str] = Field(default_factory=list)
    is_synthetic: Literal[True] = True


class ReportArtifactMetadata(BaseModel):
    """Safe public metadata for a generated downloadable report (no filesystem paths)."""

    model_config = ConfigDict(extra="forbid")

    artifact_id: str = Field(pattern=r"^rep_[A-Za-z0-9_-]{20,48}$")
    title: str = Field(min_length=1, max_length=200)
    filename: str = Field(min_length=1, max_length=160)
    report_type: str = Field(min_length=1, max_length=64)
    report_format: ReportFormat
    content_type: str = Field(min_length=1, max_length=120)
    size_bytes: int = Field(ge=1)
    sha256: str = Field(min_length=64, max_length=64)
    record_count: int = Field(ge=0)
    download_url: str = Field(min_length=1, max_length=200)
    created_at: str = Field(min_length=1, max_length=64)
    is_synthetic: Literal[True] = True
