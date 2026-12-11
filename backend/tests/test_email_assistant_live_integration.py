"""Non-destructive live integration tests for Neon PostgreSQL email persistence and S3 object storage.

Deselected by default in pytest.ini (`-m "not integration"`). Run explicitly with:
    pytest -m integration tests/test_email_assistant_live_integration.py -v
"""
from __future__ import annotations

from io import BytesIO
import uuid

import pytest
from reportlab.pdfgen import canvas

from app.config import get_settings
from app.main import _create_artifact_store
from app.reports.storage import ArtifactNotFoundError
from app.services.email_assistant import EmailAssistantService, EmailDraftInput


def _sample_pdf() -> bytes:
    buf = BytesIO()
    canvas.Canvas(buf).save()
    return buf.getvalue()


@pytest.mark.integration
def test_live_neon_email_persistence_roundtrip() -> None:
    """Verify real PostgreSQL pool lifecycle, versioning, approval invalidation, restart recovery, and cleanup."""
    settings = get_settings()
    if settings.email_database_url is None:
        pytest.skip("EMAIL_DATABASE_URL is not configured for live Neon PostgreSQL integration test.")

    db_url = settings.email_database_url.get_secret_value()
    owner = f"integration-test-{uuid.uuid4().hex[:12]}"
    svc1 = EmailAssistantService(database_url=db_url)
    try:
        draft = svc1.create(
            EmailDraftInput(recipient="integration-check@synthetic-demo.local", subject="PG Integration V1", body="Initial"),
            owner_principal=owner,
        )
        svc1.approve(draft.id, owner, owner)
        edited = svc1.edit(
            draft.id,
            EmailDraftInput(recipient="integration-check@synthetic-demo.local", subject="PG Integration V2", body="Edited"),
            owner_principal=owner,
        )
        assert edited.version == 2
        assert edited.approval_hash is None

        # Simulate process restart with a fresh EmailAssistantService + pool
        svc2 = EmailAssistantService(database_url=db_url)
        try:
            restored = svc2.get(draft.id, owner)
            assert restored.subject == "PG Integration V2"
            assert [v.version for v in svc2.versions(draft.id, owner)] == [1, 2]
            assert [e["action"] for e in svc2.audit(draft.id, owner)] == ["created", "approved", "edited"]
            svc2.cancel(draft.id, owner, owner)
            svc2.delete(draft.id, owner, owner)
        finally:
            svc2.close()
    finally:
        svc1.close()


@pytest.mark.integration
def test_live_s3_object_storage_roundtrip() -> None:
    """Verify real S3/Neon Object Storage upload, restart rehydration, ownership check, and cleanup."""
    settings = get_settings()
    if not all((
        settings.email_artifact_bucket,
        settings.aws_access_key_id,
        settings.aws_secret_access_key,
        settings.aws_endpoint_url_s3,
        settings.aws_region,
    )):
        pytest.skip("S3 object-storage environment variables are not configured for live integration test.")

    owner = f"integration-test-{uuid.uuid4().hex[:12]}"
    store1 = _create_artifact_store(settings)
    payload = _sample_pdf()
    artifact = store1.save_artifact(
        title="Live S3 Integration Test",
        report_type="delayed_projects",
        report_format="pdf",
        record_count=1,
        payload=payload,
        owner_principal=owner,
    )
    try:
        store2 = _create_artifact_store(settings)
        meta, raw = store2.read_artifact_bytes(artifact.artifact_id, owner_principal=owner)
        assert meta.artifact_id == artifact.artifact_id
        assert raw == payload
        with pytest.raises(ArtifactNotFoundError):
            store2.read_artifact_bytes(artifact.artifact_id, owner_principal="other-principal")
    finally:
        store1.delete_artifact(artifact.artifact_id, owner_principal=owner)
