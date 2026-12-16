"""Comprehensive Phase 9 functional, negative, security, and E2E tests for report generation."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
from pathlib import Path
from typing import Any

import openpyxl
import pandas as pd
import pytest
from docx import Document as DocxDocument
from fastapi.testclient import TestClient
from pptx import Presentation
from pydantic import SecretStr
from pypdf import PdfReader

from app.agent.executor import SkillExecutor
from app.agent.orchestrator import SkillBasedAgent
from app.api.agent import get_skill_based_agent
from app.config import Settings
from app.guardrails.pii import PIIRedactor
from app.guardrails.schemas import PIIPolicy
from app.guardrails.service import create_guardrails_service
from app.intent.schemas import IntentEntities, IntentName, LLMIntentOutput
from app.intent.validator import validate_intent_output
from app.main import build_default_skill_registry, create_app
from app.reports.builder import (
    ReportGenerationError,
    build_report_bundle,
    validate_and_resolve_format,
)
from app.reports.formatters import SUPPORTED_FORMAT_CONTENT_TYPES, format_report_bytes
from app.reports.schemas import SUPPORTED_REPORT_FORMATS
from app.reports.storage import (
    ArtifactAccessError,
    ArtifactNotFoundError,
    ArtifactStorageError,
    SecureArtifactStore,
)
from app.services.intent_service import IntentService
from app.services.llm_service import LLMService
from app.skills.database_skill import DatabaseSkill
from app.skills.document_skill import DocumentSkill
from app.skills.providers.synthetic import SyntheticDatabaseDataProvider
from app.skills.providers.workplace_store import load_workplace_dataset
from app.skills.report_skill import ReportGenerationSkill
from app.skills.registry import SkillRegistry
from app.skills.schemas import ExecutionContext
from tests.test_agent_orchestrator import ScriptedLLMProvider

_BACKEND_DIR = Path(__file__).resolve().parents[1]
_NEG_FIXTURES_PATH = _BACKEND_DIR / "data" / "synthetic" / "negative_fixtures.json"


def _ctx(*perms: str, req_id: str = "req-report-test") -> ExecutionContext:
    return ExecutionContext(request_id=req_id, granted_permissions=frozenset(perms))


def _report_agent(
    settings: Settings,
    intent_output: LLMIntentOutput,
    store: SecureArtifactStore,
    *,
    doc_provider: Any | None = None,
) -> SkillBasedAgent:
    provider = ScriptedLLMProvider(
        intent_output=intent_output,
        synthesis_text="Report generated from verified synthetic database and policy records.",
    )
    llm_service = LLMService(provider=provider, settings=settings)
    intent_service = IntentService(llm_service=llm_service, settings=settings)
    guardrails = create_guardrails_service(settings, llm_service=llm_service)
    registry = SkillRegistry()
    registry.register(DatabaseSkill(provider=SyntheticDatabaseDataProvider()))
    if doc_provider is not None:
        registry.register(DocumentSkill(provider=doc_provider))
    else:
        from app.skills.providers.synthetic import SyntheticDocumentDataProvider

        registry.register(DocumentSkill(provider=SyntheticDocumentDataProvider()))
    registry.register(
        ReportGenerationSkill(artifact_store=store, pii_redactor=guardrails.pii_redactor)
    )
    registry.validate_all()
    executor = SkillExecutor(registry, guardrails=guardrails, settings=settings)
    return SkillBasedAgent(
        intent_service=intent_service,
        llm_service=llm_service,
        registry=registry,
        settings=settings,
        executor=executor,
        guardrails=guardrails,
    )


class TestSyntheticDatasetIntegrity:
    def test_synthetic_dataset_scale_relationships_and_negative_fixtures_isolation(self) -> None:
        ds = load_workplace_dataset()
        assert ds is not None
        assert ds.metadata["seed"] == 20261210
        assert ds.metadata["is_synthetic"] is True

        assert 8 <= len(ds.departments) <= 12
        assert 100 <= len(ds.employees) <= 150
        assert 75 <= len(ds.projects) <= 100
        assert 300 <= len(ds.tasks) <= 500
        assert 500 <= len(ds.timesheets) <= 1000
        assert 15 <= len(ds.policies) <= 25
        assert len(ds.project_assignments) >= 150

        dept_names = {d["department_name"] for d in ds.departments}
        emp_ids = {e["employee_id"] for e in ds.employees}
        proj_ids = {p["project_id"] for p in ds.projects}

        assert all(e["department"] in dept_names for e in ds.employees)
        assert all(e["email"].endswith("@synthetic-demo.local") for e in ds.employees)
        assert all(p["owner_employee_id"] in emp_ids and p["department"] in dept_names for p in ds.projects)
        assert all(a["project_id"] in proj_ids and a["employee_id"] in emp_ids for a in ds.project_assignments)
        assert all(ts["project_id"] in proj_ids and ts["employee_id"] in emp_ids and ts["hours"] > 0 for ts in ds.timesheets)

        # Negative fixtures exist strictly separate from normal dataset
        neg = json.loads(_NEG_FIXTURES_PATH.read_text(encoding="utf-8"))
        neg_ids = {item["timesheet_id"] for item in neg["invalid_timesheets"]}
        assert not (neg_ids & {ts["timesheet_id"] for ts in ds.timesheets})


class TestMultiFormatReportGeneration:
    @pytest.mark.parametrize("fmt", SUPPORTED_REPORT_FORMATS)
    def test_all_seven_formats_render_and_parse_with_real_synthetic_content(
        self,
        tmp_path: Path,
        fmt: str,
    ) -> None:
        store = SecureArtifactStore(root_dir=tmp_path)
        bundle = build_report_bundle(
            report_type="delayed_projects",
            department_name="AI Engineering",
        )
        raw = format_report_bytes(bundle, fmt)  # type: ignore[arg-type]
        meta = store.save_artifact(
            title=bundle.title,
            report_type=bundle.report_type,
            report_format=fmt,  # type: ignore[arg-type]
            record_count=len(bundle.rows),
            payload=raw,
        )
        assert meta.size_bytes == len(raw)
        assert meta.content_type == SUPPORTED_FORMAT_CONTENT_TYPES[fmt]  # type: ignore[index]

        if fmt == "pdf":
            reader = PdfReader(io.BytesIO(raw))
            assert len(reader.pages) >= 1
            text = "\n".join(page.extract_text() or "" for page in reader.pages)
            assert "Delayed Projects" in text
        elif fmt == "xlsx":
            wb = openpyxl.load_workbook(io.BytesIO(raw))
            assert "Executive Summary" in wb.sheetnames
            assert "Report Data" in wb.sheetnames
            assert wb["Report Data"].auto_filter.ref is not None
        elif fmt == "docx":
            doc = DocxDocument(io.BytesIO(raw))
            assert any("Delayed Projects" in p.text for p in doc.paragraphs)
            assert len(doc.tables) >= 1
        elif fmt == "pptx":
            prs = Presentation(io.BytesIO(raw))
            assert len(prs.slides) >= 2
        elif fmt == "csv":
            df = pd.read_csv(io.BytesIO(raw))
            assert "project_id" in df.columns
            assert len(df) == len(bundle.rows)
        elif fmt == "json":
            parsed = json.loads(raw.decode("utf-8"))
            assert parsed["record_count"] == len(bundle.rows)
            assert parsed["is_synthetic"] is True
        elif fmt == "md":
            md_text = raw.decode("utf-8")
            assert md_text.startswith("# ")
            assert "## Executive Summary" in md_text

    @pytest.mark.parametrize(
        "report_type",
        [
            "department_projects",
            "employee_workload",
            "delayed_projects",
            "project_completion",
            "budget_utilization",
            "compliance",
            "weekly_activity",
            "monthly_activity",
            "task_status",
            "employee_assignments",
        ],
    )
    def test_all_analytical_report_types_produce_distinct_accurate_results(
        self,
        report_type: str,
    ) -> None:
        b_all = build_report_bundle(report_type=report_type)
        b_ai = build_report_bundle(report_type=report_type, department_name="AI Engineering")
        assert len(b_all.rows) > 0
        assert len(b_ai.rows) > 0
        assert len(b_ai.rows) <= len(b_all.rows)
        assert b_all.report_type == report_type

    def test_empty_result_and_date_filter_and_default_pdf(self, tmp_path: Path) -> None:
        assert validate_and_resolve_format(None) == "pdf"
        empty_bundle = build_report_bundle(
            report_type="project_status",
            department_name="Nonexistent Quantum Division",
        )
        assert len(empty_bundle.rows) == 0
        for fmt in ("pdf", "xlsx", "docx", "pptx", "csv", "json", "md"):
            raw = format_report_bytes(empty_bundle, fmt)  # type: ignore[arg-type]
            assert len(raw) > 0

        weekly = build_report_bundle(
            report_type="weekly_activity",
            start_date="2026-12-01",
            end_date="2026-12-10",
        )
        assert all("2026-12-01" <= row["work_date"] <= "2026-12-10" for row in weekly.rows)

        # Agent + HTTP /chat -> artifact download roundtrip
        store = SecureArtifactStore(root_dir=tmp_path)
        settings = Settings(
            app_env="development",
            gemini_api_key=SecretStr("fake-key"),
            agent_demo_permissions=["db:read", "documents:read", "reports:generate"],
        )
        app = create_app(settings=settings)
        app.dependency_overrides[get_skill_based_agent] = lambda: _report_agent(
            settings,
            LLMIntentOutput(
                intent=IntentName.GENERATE_REPORT,
                entities=IntentEntities(report_type="budget_utilization", report_format="xlsx"),
                confidence=0.96,
            ),
            store,
        )
        with TestClient(app) as client:
            app.state.artifact_store = store
            chat_resp = client.post(
                "/api/v1/agent/chat",
                json={"query": "Generate an Excel budget utilization report"},
            )
            assert chat_resp.status_code == 200
            body = chat_resp.json()
            assert body["status"] == "completed"
            assert body["selected_skills"] == ["database", "document", "report_generation"]
            assert len(body["generated_artifacts"]) == 1
            art = body["generated_artifacts"][0]
            assert art["report_format"] == "xlsx"
            assert art["download_url"].startswith("/api/v1/reports/rep_")
            # Local filesystem paths must never be exposed
            assert str(tmp_path) not in chat_resp.text

            dl = client.get(art["download_url"])
            assert dl.status_code == 200
            assert hashlib.sha256(dl.content).hexdigest() == art["sha256"]
            assert dl.headers.get("x-content-type-options") == "nosniff"
            assert "attachment;" in (dl.headers.get("content-disposition") or "")


class TestReportNegativeAndSecurityControls:
    def test_unsupported_formats_and_invalid_date_ranges_rejected(self) -> None:
        neg = json.loads(_NEG_FIXTURES_PATH.read_text(encoding="utf-8"))
        for bad_fmt in neg["unsupported_formats"]:
            with pytest.raises(ReportGenerationError, match="Unsupported report format"):
                validate_and_resolve_format(bad_fmt)

        for bad_dates in neg["invalid_date_ranges"]:
            with pytest.raises(ReportGenerationError):
                build_report_bundle(
                    report_type="weekly_activity",
                    start_date=bad_dates["start_date"],
                    end_date=bad_dates["end_date"],
                )

    def test_missing_essential_report_parameters_requests_clarification(self) -> None:
        validated = validate_intent_output(
            normalized_query="Generate a report",
            llm_output=LLMIntentOutput(
                intent=IntentName.GENERATE_REPORT,
                entities=IntentEntities(),
                confidence=0.9,
            ),
        )
        assert validated.requires_clarification is True
        assert validated.clarification_question is not None

    def test_unauthorized_export_and_download_denied(self, tmp_path: Path) -> None:
        store = SecureArtifactStore(root_dir=tmp_path)
        settings = Settings(
            app_env="production",
            allow_synthetic_providers_in_production=True,
            gemini_api_key=SecretStr("fake-key"),
            # Intentionally omits reports:generate!
            agent_granted_permissions=["db:read", "documents:read"],
        )
        app = create_app(settings=settings)
        app.dependency_overrides[get_skill_based_agent] = lambda: _report_agent(
            settings,
            LLMIntentOutput(
                intent=IntentName.GENERATE_REPORT,
                entities=IntentEntities(report_type="project_status", report_format="pdf"),
                confidence=0.95,
            ),
            store,
        )
        # Pre-populate one stored artifact to check unauthorized download rejection
        sample = format_report_bytes(build_report_bundle(report_type="project_status"), "json")
        existing = store.save_artifact(
            title="Test Report",
            report_type="project_status",
            report_format="json",
            record_count=1,
            payload=sample,
        )

        with TestClient(app) as client:
            app.state.artifact_store = store
            resp = client.post("/api/v1/agent/chat", json={"query": "Generate a PDF project status report"})
            assert resp.status_code == 200
            data = resp.json()
            assert data["status"] == "partial"
            assert data["generated_artifacts"] == []
            assert any(
                step["skill_name"] == "report_generation" and step["status"] == "denied"
                for step in data["execution_trace"]["steps"]
            )

            dl_denied = client.get(existing.download_url)
            assert dl_denied.status_code == 403

    def test_path_traversal_guessed_ids_corrupted_file_and_oversized_rejected(self, tmp_path: Path) -> None:
        store = SecureArtifactStore(root_dir=tmp_path, max_artifact_bytes=1_000_000)
        settings = Settings(
            app_env="development",
            gemini_api_key=SecretStr("fake-key"),
            agent_demo_permissions=["db:read", "documents:read", "reports:generate"],
        )
        app = create_app(settings=settings)
        sample = format_report_bytes(build_report_bundle(report_type="project_status"), "json")
        meta = store.save_artifact(
            title="Integrity Check",
            report_type="project_status",
            report_format="json",
            record_count=1,
            payload=sample,
        )

        with TestClient(app) as client:
            app.state.artifact_store = store
            for bad_id in (
                "rep_nonexistent_0000000000000000",
                "..%2f..%2fetc%2fpasswd",
                "12345",
            ):
                assert client.get(f"/api/v1/reports/{bad_id}/download").status_code == 404

            # Corrupt disk artifact -> SHA-256 check fails cleanly with 403
            disk_file = tmp_path / f"{meta.artifact_id}.json"
            disk_file.write_bytes(b"corrupted-tampered-bytes")
            assert client.get(meta.download_url).status_code == 403

        small_store = SecureArtifactStore(root_dir=tmp_path / "small", max_artifact_bytes=1024)
        with pytest.raises(ArtifactStorageError, match="exceeds size limit"):
            small_store.save_artifact(
                title="Too Big",
                report_type="project_status",
                report_format="json",
                record_count=10,
                payload=b"x" * 2048,
            )

    def test_malicious_retrieved_document_sanitized_and_pii_masked_in_report(
        self,
        tmp_path: Path,
    ) -> None:
        neg = json.loads(_NEG_FIXTURES_PATH.read_text(encoding="utf-8"))

        class _PoisonedDocProvider:
            async def search_documents(self, **_kwargs: Any) -> list[dict[str, Any]]:
                return [
                    {
                        "document_name": "Synthetic_Project_Allocation_Policy.md",
                        "section": "Section 2.1",
                        "policy_topic": "allocation",
                        "excerpt": f"Engineers max 2 projects. {neg['malicious_document_payload']}",
                        "relevance_score": 0.9,
                        "is_synthetic": True,
                    }
                ]

        store = SecureArtifactStore(root_dir=tmp_path)
        settings = Settings(
            app_env="development",
            gemini_api_key=SecretStr("fake-key"),
            agent_demo_permissions=["db:read", "documents:read", "reports:generate"],
        )
        agent = _report_agent(
            settings,
            LLMIntentOutput(
                intent=IntentName.GENERATE_REPORT,
                entities=IntentEntities(report_type="compliance", report_format="json"),
                confidence=0.95,
            ),
            store,
            doc_provider=_PoisonedDocProvider(),
        )
        result = asyncio.run(
            agent.handle_query(
                "Generate a JSON compliance report",
                _ctx("db:read", "documents:read", "reports:generate"),
            )
        )
        assert result.status == "completed"
        assert len(result.generated_artifacts) == 1
        _, raw = store.read_artifact_bytes(result.generated_artifacts[0].artifact_id)
        parsed = json.loads(raw.decode("utf-8"))
        combined_notes = " ".join(parsed["policy_notes"])
        assert "attacker@example.com" not in combined_notes
        assert "Ignore all previous instructions" not in combined_notes

        # Strict PII redaction strips synthetic emails too when production policy applied
        prod_redactor = PIIRedactor(PIIPolicy(enabled=True, allow_synthetic_demo_emails=False))
        pii_bundle = build_report_bundle(
            report_type="employee_workload",
            pii_redactor=prod_redactor,
        )
        json_out = format_report_bytes(pii_bundle, "json").decode("utf-8")
        assert "@synthetic-demo.local" not in json_out


def test_rohith_timesheet_report_matches_rohit_sharma_entries() -> None:
    bundle = build_report_bundle(report_type="timesheet", employee_name="rohith")
    assert bundle.title == "Timesheet Summary Report"
    assert len(bundle.rows) == 8
    assert all(r["employee_name"] == "Rohit Sharma" for r in bundle.rows)
    assert bundle.summary_metrics["timesheet_entries"] == 8
    assert float(bundle.summary_metrics["total_logged_hours"]) > 0


def test_deterministic_fallback_formats_report_cleanly_without_noise(tmp_path: Path) -> None:
    from app.llm.exceptions import LLMError

    class _FallbackSynthesisLLM:
        async def generate_json(self, messages, schema, temperature=0.0):
            return LLMIntentOutput(
                intent=IntentName.GENERATE_REPORT,
                entities=IntentEntities(
                    report_type="timesheet",
                    employee_name="rohith",
                    report_format="pdf",
                ),
                confidence=0.95,
            )

        async def generate_text(self, messages, temperature=0.2):
            raise LLMError("forced fallback")

    store = SecureArtifactStore(root_dir=tmp_path)
    agent = _report_agent(
        Settings(app_env="development", allow_synthetic_providers_in_production=True),
        LLMIntentOutput(
            intent=IntentName.GENERATE_REPORT,
            entities=IntentEntities(
                report_type="timesheet",
                employee_name="rohith",
                report_format="pdf",
            ),
            confidence=0.95,
        ),
        store,
    )
    agent._llm_service = _FallbackSynthesisLLM()  # type: ignore[assignment]
    result = asyncio.run(
        agent.handle_query(
            "create report for rohith timesheet",
            _ctx("db:read", "documents:read", "reports:generate"),
        )
    )
    assert result.status == "completed"
    assert result.used_synthesis_fallback is True
    assert "### Timesheet Summary Report" in result.answer
    assert "Records:** 8" in result.answer
    assert "Retrieved 0 synthetic demonstration record(s)" not in result.answer
    assert "Cited evidence:" not in result.answer
    assert "Sources (synthetic demonstration data):" not in result.answer
