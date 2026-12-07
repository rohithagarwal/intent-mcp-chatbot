"""Phase 1 foundation tests for FastAPI health, configuration, and logging."""

import json
import logging
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.config import Settings
from app.main import create_app
from app.utils.logging import StructuredJsonFormatter, redact_sensitive


@pytest.fixture()
def client() -> TestClient:
    """Create an isolated FastAPI TestClient with test settings."""
    test_settings = Settings(app_env="test", log_level="INFO")
    app = create_app(settings=test_settings)
    with TestClient(app) as test_client:
        yield test_client


def test_health_endpoint_returns_ok(client: TestClient) -> None:
    """GET /health returns 200 and a valid HealthResponse payload."""
    response = client.get("/health")

    assert response.status_code == 200
    assert "X-Request-ID" in response.headers

    payload = response.json()
    assert payload["status"] == "ok"
    assert payload["app_name"] == "Intent-Based AI Chatbot with MCP"
    assert payload["version"] == "0.1.0"
    assert payload["environment"] == "test"
    parsed_ts = datetime.fromisoformat(payload["timestamp"])
    assert parsed_ts.tzinfo is not None


def test_health_preserves_valid_request_id(client: TestClient) -> None:
    """A valid caller-supplied X-Request-ID is preserved in the response header."""
    response = client.get("/health", headers={"X-Request-ID": "req-phase1-check"})

    assert response.status_code == 200
    assert response.headers["X-Request-ID"] == "req-phase1-check"


def test_health_replaces_unsafe_request_id(client: TestClient) -> None:
    """Malformed or overly complex X-Request-ID values are replaced with a UUID."""
    response = client.get("/health", headers={"X-Request-ID": "bad\nid;drop table"})

    assert response.status_code == 200
    returned_id = response.headers["X-Request-ID"]
    assert returned_id != "bad\nid;drop table"
    assert len(returned_id) == 36


def test_swagger_and_openapi_available(client: TestClient) -> None:
    """OpenAPI schema and Swagger UI should be reachable."""
    openapi_resp = client.get("/openapi.json")
    assert openapi_resp.status_code == 200
    assert "/health" in openapi_resp.json()["paths"]

    docs_resp = client.get("/docs")
    assert docs_resp.status_code == 200


def test_settings_rejects_invalid_log_level() -> None:
    """Settings should fail fast when given an unsupported log level."""
    with pytest.raises(ValidationError):
        Settings(log_level="VERBOSE")


def test_structured_logging_redacts_sensitive_fields() -> None:
    """Sensitive keys must be masked before log serialization."""
    sanitized = redact_sensitive(
        {
            "user": "rohith",
            "api_key": "secret-value",
            "nested": {"database_url": "postgresql://user:pass@host/db"},
        }
    )
    assert sanitized["user"] == "rohith"
    assert sanitized["api_key"] == "***REDACTED***"
    assert sanitized["nested"]["database_url"] == "***REDACTED***"

    formatter = StructuredJsonFormatter()
    record = logging.LogRecord(
        name="app.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Testing redaction",
        args=(),
        exc_info=None,
    )
    record.token = "should-not-appear"
    record.prompt_tokens = 42
    formatted = json.loads(formatter.format(record))
    assert formatted["context"]["token"] == "***REDACTED***"
    assert formatted["context"]["prompt_tokens"] == 42
