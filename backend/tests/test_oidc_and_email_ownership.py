"""OIDC verification and principal-scoped email lifecycle tests."""
from __future__ import annotations

import asyncio
import json
from io import BytesIO
import time
from types import SimpleNamespace

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from starlette.requests import Request

from app.config import Settings
from app.security.oidc import resolve_oidc_execution_context
from app.services.email_assistant import EmailAssistantService, EmailDraftInput
from app.skills.schemas import ExecutionContext
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError


@pytest.fixture
def issuer_material():
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk.update({"kid": "test-key", "use": "sig", "alg": "RS256"})
    return private_key, {"keys": [jwk]}


def _request(token: str, jwks: dict) -> Request:
    app = SimpleNamespace(state=SimpleNamespace(oidc_jwks_cache=None))
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=jwks)
    app.state.oidc_http_transport = httpx.MockTransport(handler)
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "GET", "scheme": "https", "path": "/", "raw_path": b"/",
        "query_string": b"", "headers": [(b"authorization", f"Bearer {token}".encode())],
        "server": ("test", 443), "client": ("127.0.0.1", 1), "app": app,
    }
    return Request(scope)


def _token(private_key, **claims):
    defaults = {
        "iss": "https://issuer.example.test", "aud": "email-app",
        "sub": "user-123", "iat": int(time.time()), "exp": int(time.time()) + 60,
    }
    defaults.update(claims)
    return jwt.encode(defaults, private_key, algorithm="RS256", headers={"kid": "test-key"})


def test_oidc_signature_and_required_claims_create_authenticated_server_context(issuer_material):
    private_key, jwks = issuer_material
    settings = Settings(app_env="test", oidc_issuer="https://issuer.example.test", oidc_audience="email-app", oidc_jwks_url="https://issuer.example.test/keys", agent_granted_permissions=["email:draft"])
    context = asyncio.run(resolve_oidc_execution_context(_request(_token(private_key), jwks), settings))
    assert context.principal_id == "https://issuer.example.test#user-123"
    assert context.authenticated is True
    assert context.granted_permissions == frozenset({"email:draft"})


def test_oidc_accepts_ed25519_jwks_signatures():
    private_key = Ed25519PrivateKey.generate()
    jwk = json.loads(jwt.algorithms.OKPAlgorithm.to_jwk(private_key.public_key()))
    jwk.update({"kid": "ed-key", "use": "sig", "alg": "EdDSA"})
    token = jwt.encode({
        "iss": "https://issuer.example.test", "aud": "email-app", "sub": "ed-user",
        "iat": int(time.time()), "exp": int(time.time()) + 60,
    }, private_key, algorithm="EdDSA", headers={"kid": "ed-key"})
    settings = Settings(app_env="test", oidc_issuer="https://issuer.example.test", oidc_audience="email-app", oidc_jwks_url="https://issuer.example.test/keys")
    context = asyncio.run(resolve_oidc_execution_context(_request(token, {"keys": [jwk]}), settings))
    assert context.principal_id.endswith("#ed-user")


@pytest.mark.parametrize("claims", [
    {"aud": "wrong-audience"},
    {"iss": "https://attacker.example.test"},
    {"exp": int(time.time()) - 60},
    {"sub": ""},
])
def test_oidc_rejects_bad_issuer_audience_expiry_or_subject(issuer_material, claims):
    private_key, jwks = issuer_material
    settings = Settings(app_env="test", oidc_issuer="https://issuer.example.test", oidc_audience="email-app", oidc_jwks_url="https://issuer.example.test/keys")
    with pytest.raises(HTTPException) as exc:
        asyncio.run(resolve_oidc_execution_context(_request(_token(private_key, **claims), jwks), settings))
    assert exc.value.status_code == 401


def test_auth0_style_bearer_flow_authenticates_and_enforces_cross_user_draft_ownership(tmp_path, issuer_material):
    from app.main import create_app

    private_key, jwks = issuer_material
    settings = Settings(
        app_env="test", gemini_api_key=None,
        email_database_path=str(tmp_path / "auth0-api.sqlite3"),
        reports_artifact_dir=str(tmp_path / "reports"),
        oidc_issuer="https://tenant.example.auth0.com/",
        oidc_audience="https://api.example.test",
        oidc_jwks_url="https://tenant.example.auth0.com/.well-known/jwks.json",
        agent_granted_permissions=["email:draft"],
    )
    # Auth0 access tokens use the tenant issuer, custom API audience and a namespaced sub.
    def auth0_token(subject: str, signing_key=private_key, *, expiry: int | None = None) -> str:
        claims = {
            "iss": settings.oidc_issuer,
            "aud": settings.oidc_audience,
            "sub": subject,
            "iat": int(time.time()),
            "exp": expiry if expiry is not None else int(time.time()) + 60,
        }
        return jwt.encode(claims, signing_key, algorithm="RS256", headers={"kid": "test-key"})

    app = create_app(settings=settings)
    async def jwks_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=jwks)
    app.state.oidc_http_transport = httpx.MockTransport(jwks_handler)

    with TestClient(app) as client:
        alice = auth0_token("auth0|alice")
        created = client.post(
            "/api/v1/email/drafts",
            headers={"Authorization": f"Bearer {alice}"},
            json={"recipient": "manager@example.test", "subject": "Grounded", "body": "Verified details"},
        )
        assert created.status_code == 201
        draft_id = created.json()["id"]

        bob = auth0_token("auth0|bob")
        assert client.get(f"/api/v1/email/drafts/{draft_id}", headers={"Authorization": f"Bearer {bob}"}).status_code == 404
        assert client.get(f"/api/v1/email/drafts/{draft_id}", headers={"Authorization": f"Bearer {alice}"}).status_code == 200

        expired = auth0_token("auth0|expired", expiry=int(time.time()) - 60)
        assert client.post(
            "/api/v1/email/drafts",
            headers={"Authorization": f"Bearer {expired}"},
            json={"recipient": "manager@example.test", "subject": "Expired", "body": "No access"},
        ).status_code == 401

        forged = auth0_token("auth0|forged", signing_key=rsa.generate_private_key(public_exponent=65537, key_size=2048))
        assert client.post(
            "/api/v1/email/drafts",
            headers={"Authorization": f"Bearer {forged}"},
            json={"recipient": "manager@example.test", "subject": "Forged", "body": "No access"},
        ).status_code == 401
        assert client.post(
            "/api/v1/email/drafts",
            json={"recipient": "manager@example.test", "subject": "Anonymous", "body": "No access"},
        ).status_code == 401


def test_email_drafts_and_audit_events_are_scoped_to_authenticated_principal(tmp_path):
    service = EmailAssistantService(tmp_path / "owned.sqlite3")
    payload = EmailDraftInput(recipient="lead@example.test", subject="Status", body="Verified update")
    own = service.create(payload, owner_principal="issuer#alice")
    other = service.create(payload, owner_principal="issuer#bob")
    assert [draft.id for draft in service.list("issuer#alice")] == [own.id]
    with pytest.raises(KeyError):
        service.get(own.id, "issuer#bob")
    with pytest.raises(KeyError):
        service.approve(own.id, "issuer#bob")
    service.approve(own.id, "issuer#alice", "issuer#alice")
    service.send(own.id, "alice-key", "issuer#alice", "issuer#alice")
    assert service.history("issuer#alice")[0]["draft_id"] == own.id
    assert service.history("issuer#bob") == []
    audit = service.audit(own.id, "issuer#alice")
    assert {event["actor_principal"] for event in audit} == {"issuer#alice"}
    with pytest.raises(KeyError):
        service.audit(own.id, "issuer#bob")
    assert other.owner_principal == "issuer#bob"


def test_email_api_scopes_draft_actions_and_never_returns_the_principal(tmp_path):
    from app.api.dependencies import get_request_execution_context
    from app.main import create_app

    principal = {"value": "issuer#alice"}
    context = ExecutionContext(
        request_id="api-owner-test",
        granted_permissions=frozenset({"email:draft", "email:approve", "email:send"}),
        principal_id=principal["value"],
        authenticated=True,
    )
    app = create_app(settings=Settings(
        app_env="test", gemini_api_key=None,
        email_database_path=str(tmp_path / "api-email.sqlite3"),
        reports_artifact_dir=str(tmp_path / "reports"),
    ))
    app.dependency_overrides[get_request_execution_context] = lambda: context.model_copy(update={"principal_id": principal["value"]})
    with TestClient(app) as client:
        created = client.post("/api/v1/email/drafts", json={
            "recipient": "head@example.test", "subject": "Status", "body": "Verified report",
        })
        assert created.status_code == 201
        draft = created.json()
        assert "owner_principal" not in draft
        principal["value"] = "issuer#bob"
        assert client.get(f"/api/v1/email/drafts/{draft['id']}").status_code == 404
        assert client.get("/api/v1/email/drafts").json() == []
        principal["value"] = "issuer#alice"
        approved = client.post(f"/api/v1/email/drafts/{draft['id']}/approve")
        assert approved.status_code == 200
        sent = client.post(f"/api/v1/email/drafts/{draft['id']}/send", params={"idempotency_key": "api-owner-key"})
        assert sent.status_code == 200
        assert "Mock send completed" in sent.json()["result"]["message"]
        assert "owner_principal" not in sent.json()


def test_production_email_flag_requires_database_oidc_and_private_artifact_storage():
    with pytest.raises(ValidationError):
        Settings(app_env="production", email_production_enabled=True)
    configured = Settings(
        app_env="production",
        email_production_enabled=True,
        email_database_url=SecretStr("postgresql://email_app_role:example@db.example.test/neondb"),
        oidc_issuer="https://issuer.example.test",
        oidc_audience="email-app",
        oidc_jwks_url="https://issuer.example.test/keys",
        email_artifact_bucket="private-reports",
        aws_access_key_id=SecretStr("access-key-id"),
        aws_secret_access_key=SecretStr("secret-access-key"),
        aws_endpoint_url_s3="https://storage.example.test",
        aws_region="us-east-2",
    )
    assert configured.email_production_enabled is True


def test_production_email_disabled_does_not_create_ephemeral_sqlite_store(tmp_path):
    from app.main import create_app

    email_path = tmp_path / "must-not-be-created.sqlite3"
    app = create_app(settings=Settings(
        app_env="production",
        allow_synthetic_providers_in_production=True,
        gemini_api_key=None,
        email_database_path=str(email_path),
    ))
    with TestClient(app):
        assert app.state.email_operations_enabled is False
        assert app.state.email_assistant is None
        assert not email_path.exists()


def test_report_artifacts_are_principal_scoped(tmp_path):
    from reportlab.pdfgen import canvas
    from app.reports.storage import ArtifactNotFoundError, SecureArtifactStore

    output = BytesIO()
    canvas.Canvas(output).save()
    store = SecureArtifactStore(tmp_path)
    artifact = store.save_artifact(
        title="Private report", report_type="delayed_projects", report_format="pdf",
        record_count=0, payload=output.getvalue(), owner_principal="issuer#alice",
    )
    assert store.read_artifact_bytes(artifact.artifact_id, "issuer#alice")[0].artifact_id == artifact.artifact_id
    with pytest.raises(ArtifactNotFoundError):
        store.read_artifact_bytes(artifact.artifact_id, "issuer#bob")


def test_private_object_storage_artifacts_survive_store_restart_and_keep_owner():
    from reportlab.pdfgen import canvas
    from app.reports.storage import ArtifactNotFoundError, SecureArtifactStore

    class MemoryS3:
        def __init__(self):
            self.objects = {}

        def put_object(self, **kwargs):
            self.objects[(kwargs["Bucket"], kwargs["Key"])] = kwargs["Body"]

        def get_object(self, *, Bucket, Key):
            if (Bucket, Key) not in self.objects:
                raise KeyError(Key)
            return {"Body": BytesIO(self.objects[(Bucket, Key)])}

        def delete_object(self, *, Bucket, Key):
            self.objects.pop((Bucket, Key), None)

    output = BytesIO()
    canvas.Canvas(output).save()
    object_store = MemoryS3()
    first_process = SecureArtifactStore(s3_client=object_store, s3_bucket="private-reports")
    artifact = first_process.save_artifact(
        title="Restart safe", report_type="delayed_projects", report_format="pdf",
        record_count=0, payload=output.getvalue(), owner_principal="issuer#alice",
    )
    restarted_process = SecureArtifactStore(s3_client=object_store, s3_bucket="private-reports")
    restored_meta, restored_bytes = restarted_process.read_artifact_bytes(artifact.artifact_id, "issuer#alice")
    assert restored_meta.artifact_id == artifact.artifact_id
    assert restored_bytes == output.getvalue()
    with pytest.raises(ArtifactNotFoundError):
        restarted_process.read_artifact_bytes(artifact.artifact_id, "issuer#bob")
