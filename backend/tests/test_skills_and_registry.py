"""Unit tests for Phase 4 SkillRegistry, typed records, and all four skills."""

import asyncio
from typing import Any

import pytest

from app.intent.schemas import IntentName
from app.skills.api_skill import APISkill
from app.skills.base import DuplicateSkillError, SkillExecutionError, SkillNotFoundError
from app.skills.business_skill import BusinessSkill
from app.skills.database_skill import DatabaseSkill
from app.skills.document_skill import DocumentSkill
from app.skills.providers.synthetic import (
    SyntheticAPIDataProvider,
    SyntheticDatabaseDataProvider,
    SyntheticDocumentDataProvider,
)
from app.skills.registry import SkillRegistry
from app.skills.schemas import (
    APISkillInput,
    BusinessSkillInput,
    DatabaseSkillInput,
    DocumentExcerptRecord,
    DocumentSkillInput,
    ExecutionContext,
    ProjectRecord,
)


def _ctx(*perms: str) -> ExecutionContext:
    return ExecutionContext(request_id="req-skill-test", granted_permissions=frozenset(perms))


def test_skill_registry_registration_duplicate_and_lookup() -> None:
    """SkillRegistry supports unique registration, duplicate rejection, and intent lookup."""
    registry = SkillRegistry()
    db_skill = DatabaseSkill(provider=SyntheticDatabaseDataProvider())
    api_skill = APISkill(provider=SyntheticAPIDataProvider())
    doc_skill = DocumentSkill(provider=SyntheticDocumentDataProvider())
    biz_skill = BusinessSkill()

    registry.register(db_skill)
    registry.register(api_skill)
    registry.register(doc_skill)
    registry.register(biz_skill)

    assert registry.has_skill("database")
    assert registry.get("database") is db_skill
    assert [m.name for m in registry.list_metadata()] == [
        "api",
        "business",
        "database",
        "document",
    ]
    assert [s.name for s in registry.find_by_intent(IntentName.COMPARE_PROJECTS_WITH_POLICY)] == [
        "business",
        "database",
        "document",
    ]

    with pytest.raises(DuplicateSkillError):
        registry.register(DatabaseSkill(provider=SyntheticDatabaseDataProvider()))

    with pytest.raises(SkillNotFoundError):
        registry.get("nonexistent")


def test_database_skill_input_output_and_invalid_provider_rejection() -> None:
    """DatabaseSkill validates inputs and typed synthetic provider records."""
    skill = DatabaseSkill(provider=SyntheticDatabaseDataProvider())

    emp_res = asyncio.run(
        skill.execute(
            DatabaseSkillInput(operation="get_employee_details", employee_name="Rohit"),
            _ctx("db:read"),
        )
    )
    assert emp_res.is_synthetic is True
    assert emp_res.data["record_count"] == 1
    assert emp_res.data["employees"][0]["employee_id"] == "EMP-101"

    proj_res = asyncio.run(
        skill.execute(
            DatabaseSkillInput(operation="get_projects", employee_name="Rohit", project_status="pending"),
            _ctx("db:read"),
        )
    )
    assert proj_res.data["record_count"] == 1
    assert proj_res.data["projects"][0]["status"] == "pending"

    with pytest.raises(SkillExecutionError):
        asyncio.run(skill.execute({"operation": "drop_table"}, _ctx("db:read")))  # type: ignore[arg-type]

    class BadRecordProvider(SyntheticDatabaseDataProvider):
        async def get_employee_details(self, **_kwargs: Any) -> list[dict[str, Any]]:
            return [{"unexpected": "shape"}]

    bad_skill = DatabaseSkill(provider=BadRecordProvider())
    with pytest.raises(SkillExecutionError):
        asyncio.run(
            bad_skill.execute(
                DatabaseSkillInput(operation="get_employee_details", employee_name="Rohit"),
                _ctx("db:read"),
            )
        )


def test_api_skill_validates_customer_and_activities() -> None:
    """APISkill validates CRM profiles and activity arrays into typed output."""
    skill = APISkill(provider=SyntheticAPIDataProvider())
    res = asyncio.run(
        skill.execute(
            APISkillInput(operation="get_customer_activity", customer_name="Acme Corp"),
            _ctx("api:read"),
        )
    )
    assert res.is_synthetic is True
    assert res.data["customer"]["customer_id"] == "CUST-501"
    assert len(res.data["activities"]) == 2
    assert res.sources == ["synthetic_demo_crm_api:customers"]

    with pytest.raises(SkillExecutionError):
        asyncio.run(skill.execute({"operation": "unknown"}, _ctx("api:read")))  # type: ignore[arg-type]


def test_document_skill_returns_source_attributed_excerpts() -> None:
    """DocumentSkill returns validated excerpts with document and section citations."""
    skill = DocumentSkill(provider=SyntheticDocumentDataProvider())
    res = asyncio.run(
        skill.execute(
            DocumentSkillInput(operation="search_documents", policy_topic="leave policy"),
            _ctx("documents:read"),
        )
    )
    assert res.is_synthetic is True
    assert res.data["excerpt_count"] == 1
    assert "Synthetic_Company_Leave_Policy.docx" in res.sources[0]

    with pytest.raises(SkillExecutionError):
        asyncio.run(skill.execute({"unexpected": 123}, _ctx("documents:read")))  # type: ignore[arg-type]


def test_business_skill_evaluates_projects_against_policy() -> None:
    """BusinessSkill combines project and policy records into allocation findings."""
    skill = BusinessSkill()
    projects = [
        ProjectRecord(
            project_id="PRJ-1",
            project_name="Alpha",
            owner_employee="Rohit Sharma",
            owner_employee_id="EMP-101",
            status="pending",
            department="AI",
            deadline="2027-01-10",
        ),
        ProjectRecord(
            project_id="PRJ-2",
            project_name="Beta",
            owner_employee="Rohit Sharma",
            owner_employee_id="EMP-101",
            status="active",
            department="AI",
            deadline="2027-02-10",
        ),
    ]
    excerpts = [
        DocumentExcerptRecord(
            document_name="Synthetic_Project_Allocation_Policy.pdf",
            section="Section 2.1",
            policy_topic="project allocation policy",
            excerpt=(
                "Engineers may hold at most 2 concurrent active or pending projects, "
                "with no more than 1 pending project awaiting kickoff approval."
            ),
            relevance_score=0.95,
        )
    ]

    res = asyncio.run(
        skill.execute(
            BusinessSkillInput(
                operation="compare_projects_with_policy",
                employee_name="Rohit",
                policy_topic="project allocation policy",
                projects=projects,
                policy_excerpts=excerpts,
            ),
            _ctx("business:execute"),
        )
    )
    assert res.is_synthetic is True
    assert res.data["project_count"] == 2
    assert all(f["status"] == "compliant" for f in res.data["findings"])
    assert len(res.sources) == 2
