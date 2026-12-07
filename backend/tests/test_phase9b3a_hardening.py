"""Stage 9B-3A tests: HTTP security headers, pure ASGI ordering, streaming body limits,
global 500 sanitization, CORS exposure, recursive log redaction, and MCP stderr logging.
"""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError

from app.agent.schemas import PlanValidationError
from app.api.agent import get_skill_based_agent
from app.config import Settings
from app.main import create_app
from app.utils.logging import StructuredJsonFormatter, redact_sensitive

_BACKEND_DIR = Path(__file__).resolve().parent.parent


def _add_faulty_test_routes(app: Any) -> None:
    router = APIRouter()

    @router.get("/api/v1/test-crash")
    async def _crash() -> dict[str, Any]:
        raise RuntimeError(
            "DB failed postgresql://intent_readonly:LeakPass9876@ep-canary.neon.tech/neondb "
            "with AIzaSyCanaryLeakKey1234567890 in C:\\private\\backend\\secret.py"
        )

    @router.post("/api/v1/test-echo")
    async def _echo(payload: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "size": len(json.dumps(payload))}

    app.include_router(router)


async def _raw_asgi_post(
    app: Any,
    path: str,
    chunks: list[bytes],
    headers: list[tuple[bytes, bytes]],
    *,
    client: tuple[str, int] = ("127.0.0.1", 12345),
    scheme: str = "http",
) -> tuple[int, dict[str, str], bytes]:
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": scheme,
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": [(k.lower(), v) for k, v in headers],
        "client": client,
        "server": ("testserver", 80),
    }
    queue = list(chunks)
    receive_calls = 0

    async def receive() -> dict[str, Any]:
        nonlocal receive_calls
        receive_calls += 1
        if queue:
            body = queue.pop(0)
            return {"type": "http.request", "body": body, "more_body": bool(queue)}
        return {"type": "http.request", "body": b"", "more_body": False}

    status_code = 0
    resp_headers: dict[str, str] = {}
    body_parts: list[bytes] = []

    async def send(message: dict[str, Any]) -> None:
        nonlocal status_code, resp_headers
        if message["type"] == "http.response.start":
            status_code = int(message["status"])
            resp_headers = {
                k.decode("latin-1").lower(): v.decode("latin-1")
                for k, v in message.get("headers", ())
            }
        elif message["type"] == "http.response.body":
            body_parts.append(message.get("body", b""))

    await app(scope, receive, send)
    return status_code, resp_headers, b"".join(body_parts)


class TestProductionConfigValidators:
    def test_rejects_debug_wildcard_cors_and_unbacked_hsts_subdomains(self) -> None:
        with pytest.raises(ValidationError, match="DEBUG=true"):
            Settings(
                _env_file=None,
                app_env="production",
                allow_synthetic_providers_in_production=True,
                debug=True,
            )

        with pytest.raises(ValidationError, match="Wildcard CORS_ORIGINS"):
            Settings(
                _env_file=None,
                app_env="production",
                allow_synthetic_providers_in_production=True,
                cors_origins=["https://app.example.com", "*"],
            )

        with pytest.raises(ValidationError, match="HSTS_INCLUDE_SUBDOMAINS=true"):
            Settings(
                _env_file=None,
                app_env="production",
                allow_synthetic_providers_in_production=True,
                hsts_include_subdomains=True,
                https_enforced=False,
                trusted_proxy_ips=[],
            )

        with pytest.raises(ValidationError):
            Settings(_env_file=None, trusted_proxy_ips=["not-an-ip"])


class TestSecurityHeadersCORSAndGlobalExceptions:
    def test_security_headers_cors_and_request_id_preserved_across_all_responses(
        self,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        origin = "http://localhost:5173"
        settings = Settings(
            _env_file=None,
            app_env="test",
            gemini_api_key=None,
            cors_origins=[origin],
        )
        app = create_app(settings=settings)
        _add_faulty_test_routes(app)

        with TestClient(app, raise_server_exceptions=False) as client:
            # 1. 200 OK
            r200 = client.get("/api/v1/agent/skills", headers={"Origin": origin, "X-Request-ID": "req-200"})
            # 2. 404 Not Found
            r404 = client.get("/api/v1/does-not-exist", headers={"Origin": origin, "X-Request-ID": "req-404"})
            # 3. 503 Unavailable (agent missing when LLM unconfigured)
            r503 = client.post(
                "/api/v1/agent/chat",
                json={"query": "Show all projects"},
                headers={"Origin": origin, "X-Request-ID": "req-503"},
            )
            # 4. 422 Validation Error (with agent dependency wired so Pydantic body validation runs)
            class _StubAgent:
                async def handle_query(self, query: str, context: Any) -> Any:
                    raise AssertionError("422 should fail before handle_query")

            app.dependency_overrides[get_skill_based_agent] = lambda: _StubAgent()
            r422 = client.post(
                "/api/v1/agent/chat",
                json={"query": ""},
                headers={"Origin": origin, "X-Request-ID": "req-422"},
            )
            app.dependency_overrides.clear()
            # 5. Unhandled 500
            capsys.readouterr()
            r500 = client.get("/api/v1/test-crash", headers={"Origin": origin, "X-Request-ID": "req-500"})
            log_out = capsys.readouterr().out
            # 6. Preflight OPTIONS
            r_opt = client.options(
                "/api/v1/agent/chat",
                headers={
                    "Origin": origin,
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Headers": "Content-Type, X-Request-ID",
                    "X-Request-ID": "req-opt",
                },
            )
            # 7. Disallowed origin gets zero CORS headers even on 500
            r500_evil = client.get(
                "/api/v1/test-crash",
                headers={"Origin": "https://evil.example", "X-Request-ID": "req-evil"},
            )

        assert r200.status_code == 200
        assert r404.status_code == 404
        assert r422.status_code == 422
        assert r503.status_code == 503
        assert r500.status_code == 500
        assert r_opt.status_code == 200
        assert r500_evil.status_code == 500

        for expected_id, resp in (
            ("req-200", r200),
            ("req-404", r404),
            ("req-422", r422),
            ("req-503", r503),
            ("req-500", r500),
            ("req-opt", r_opt),
        ):
            assert resp.headers.get("x-request-id") == expected_id
            assert resp.headers.get("x-content-type-options") == "nosniff"
            assert resp.headers.get("x-frame-options") == "DENY"
            assert resp.headers.get("referrer-policy") == "no-referrer"
            assert "camera=()" in (resp.headers.get("permissions-policy") or "")
            assert resp.headers.get("content-security-policy") == "default-src 'none'; frame-ancestors 'none'"
            assert resp.headers.get("cache-control") == "no-store"
            assert resp.headers.get("access-control-allow-origin") == origin
            if resp is not r_opt:
                assert "X-Request-ID" in (resp.headers.get("access-control-expose-headers") or "")
            else:
                assert resp.headers.get("access-control-max-age") == "600"
            # HSTS must NOT be set on test HTTP
            assert "strict-transport-security" not in resp.headers

        # Disallowed origin has no ACAO header, yet keeps security headers and X-Request-ID
        assert "access-control-allow-origin" not in r500_evil.headers
        assert r500_evil.headers.get("x-request-id") == "req-evil"
        assert r500_evil.headers.get("x-content-type-options") == "nosniff"

        # Verify 500 response body leaks zero secrets/paths and stays JSON
        assert r500.json() == {"detail": "An internal server error occurred."}
        for secret in ("LeakPass9876", "ep-canary.neon.tech", "AIzaSyCanaryLeakKey", "secret.py", "Traceback"):
            assert secret not in r500.text
        for logged_secret in ("LeakPass9876", "ep-canary.neon.tech", "AIzaSyCanaryLeakKey"):
            assert logged_secret not in log_out
        assert "req-500" in log_out

    def test_plan_validation_error_and_503_do_not_leak_internal_details(self) -> None:
        settings = Settings(_env_file=None, app_env="test", gemini_api_key=None)
        app = create_app(settings=settings)

        class _ExplodingPlanAgent:
            async def handle_query(self, query: str, context: Any) -> Any:
                del query, context
                raise PlanValidationError("Internal secret table_x in postgresql://u:p@host/db")

        with TestClient(app) as client:
            # 503 when LLM missing does not disclose local file path backend/.env
            r_unavail = client.post("/api/v1/intent/detect", json={"query": "hello"})
            assert r_unavail.status_code == 503
            assert "backend/.env" not in r_unavail.text

            app.dependency_overrides[get_skill_based_agent] = lambda: _ExplodingPlanAgent()
            r_plan_err = client.post("/api/v1/agent/chat", json={"query": "Show all projects"})
            assert r_plan_err.status_code == 500
            assert r_plan_err.json() == {
                "detail": "Request planning failed due to an internal validation error."
            }
            assert "table_x" not in r_plan_err.text
            assert "postgresql://" not in r_plan_err.text

    def test_hsts_strict_conditions_and_production_docs_disabled(self) -> None:
        # 1. Production with trusted proxy and no includeSubDomains: only trusted proxy IP triggers HSTS
        prod_proxy = Settings(
            _env_file=None,
            app_env="production",
            allow_synthetic_providers_in_production=True,
            https_enforced=False,
            hsts_include_subdomains=False,
            trusted_proxy_ips=["10.0.0.0/8"],
        )
        app = create_app(settings=prod_proxy)

        async def _check() -> None:
            # Docs disabled in production by default
            with TestClient(app) as client:
                assert client.get("/docs").status_code == 404
                assert client.get("/openapi.json").status_code == 404

            # Untrusted client spoofing X-Forwarded-Proto: https -> NO HSTS
            st_spoof, hdr_spoof, _ = await _raw_asgi_post(
                app,
                "/health",
                [],
                [(b"x-forwarded-proto", b"https")],
                client=("203.0.113.5", 443),
            )
            assert st_spoof == 405
            assert "strict-transport-security" not in hdr_spoof

            # Trusted proxy sending X-Forwarded-Proto: https -> HSTS WITHOUT includeSubDomains
            _, hdr_trusted, _ = await _raw_asgi_post(
                app,
                "/health",
                [],
                [(b"x-forwarded-proto", b"https")],
                client=("10.1.2.3", 443),
            )
            assert hdr_trusted.get("strict-transport-security") == "max-age=31536000"
            assert "includesubdomains" not in hdr_trusted.get("strict-transport-security", "").lower()

        asyncio.run(_check())

        # 2. Explicit opt-in includeSubDomains
        prod_sub = Settings(
            _env_file=None,
            app_env="production",
            allow_synthetic_providers_in_production=True,
            https_enforced=True,
            hsts_include_subdomains=True,
        )
        app_sub = create_app(settings=prod_sub)
        with TestClient(app_sub) as client_sub:
            h = client_sub.get("/health")
            assert h.headers.get("strict-transport-security") == "max-age=31536000; includeSubDomains"


class TestStreamingBodySizeEnforcement:
    def test_streaming_body_limit_handles_missing_incorrect_and_malformed_headers(self) -> None:
        origin = "http://localhost:5173"
        settings = Settings(
            _env_file=None,
            app_env="test",
            max_request_body_bytes=4096,
            cors_origins=[origin],
        )
        app = create_app(settings=settings)
        _add_faulty_test_routes(app)

        async def _run() -> None:
            # 1. Valid request <= 4096 bytes succeeds
            small_payload = json.dumps({"msg": "a" * 500}).encode("utf-8")
            st_ok, hdr_ok, body_ok = await _raw_asgi_post(
                app,
                "/api/v1/test-echo",
                [small_payload],
                [
                    (b"content-type", b"application/json"),
                    (b"origin", origin.encode("ascii")),
                    (b"x-request-id", b"req-body-ok"),
                ],
            )
            assert st_ok == 200
            assert json.loads(body_ok)["ok"] is True
            assert hdr_ok.get("x-request-id") == "req-body-ok"

            # 2. Missing Content-Length + chunked oversized stream -> 413 with CORS, Security & Request ID
            chunks = [b'{"msg":"' + b"x" * 2048, b"y" * 2048 + b'"}']
            st_miss, hdr_miss, body_miss = await _raw_asgi_post(
                app,
                "/api/v1/test-echo",
                chunks,
                [
                    (b"content-type", b"application/json"),
                    (b"transfer-encoding", b"chunked"),
                    (b"origin", origin.encode("ascii")),
                    (b"x-request-id", b"req-body-chunked"),
                ],
            )
            assert st_miss == 413
            assert json.loads(body_miss) == {"detail": "Request body exceeds maximum allowed size."}
            assert hdr_miss.get("x-request-id") == "req-body-chunked"
            assert hdr_miss.get("x-content-type-options") == "nosniff"
            assert hdr_miss.get("access-control-allow-origin") == origin
            assert "X-Request-ID" in hdr_miss.get("access-control-expose-headers", "")

            # 3. Spoofed tiny Content-Length: 20 with >4096 streamed bytes -> 413
            st_spoof, hdr_spoof, _ = await _raw_asgi_post(
                app,
                "/api/v1/test-echo",
                chunks,
                [
                    (b"content-type", b"application/json"),
                    (b"content-length", b"20"),
                    (b"origin", origin.encode("ascii")),
                ],
            )
            assert st_spoof == 413
            assert hdr_spoof.get("access-control-allow-origin") == origin

            # 4. Declared Content-Length > 4096 -> 413 immediately
            st_decl, hdr_decl, _ = await _raw_asgi_post(
                app,
                "/api/v1/test-echo",
                [b"{}"],
                [
                    (b"content-type", b"application/json"),
                    (b"content-length", b"99999"),
                ],
            )
            assert st_decl == 413
            assert "x-request-id" in hdr_decl

            # 5. Malformed or conflicting Content-Length -> 400
            for bad_cl in (b"-5", b"not-a-number"):
                st_bad, _, _ = await _raw_asgi_post(
                    app,
                    "/api/v1/test-echo",
                    [b"{}"],
                    [(b"content-length", bad_cl)],
                )
                assert st_bad == 400

            st_dup, _, _ = await _raw_asgi_post(
                app,
                "/api/v1/test-echo",
                [b"{}"],
                [(b"content-length", b"2"), (b"content-length", b"10")],
            )
            assert st_dup == 400

        asyncio.run(_run())


class TestRecursiveLoggingAndMCPSubprocessStderr:
    def test_recursive_redaction_covers_collections_chained_exceptions_and_no_arbitrary_repr(self) -> None:
        repr_called = {"hit": False}

        class _ExplodingReprObj:
            def __repr__(self) -> str:
                repr_called["hit"] = True
                return "SHOULD_NOT_BE_CALLED"

            def __str__(self) -> str:
                repr_called["hit"] = True
                return "SHOULD_NOT_BE_CALLED"

        try:
            try:
                raise ValueError("Root cause with postgresql://ro:RootPass888@db.example.com/app")
            except ValueError as inner:
                raise RuntimeError("Outer with AIzaSyChainedSecret9876543210") from inner
        except RuntimeError as chained:
            chained_exc = chained

        payload = {
            "prompt_tokens": 120,
            "dsn": "should-be-masked",
            "nested_set": {"AIzaSySetSecret1234567890123", "safe-tag"},
            "nested_frozenset": frozenset({"Bearer secret-token-abcdef123456"}),
            "secret_str": SecretStr("TopSecretPydanticValue"),
            "bomb": _ExplodingReprObj(),
            "exc": chained_exc,
        }
        redacted = redact_sensitive(payload)
        assert repr_called["hit"] is False
        assert redacted["prompt_tokens"] == 120
        assert redacted["dsn"] == "***REDACTED***"
        assert redacted["secret_str"] == "***REDACTED***"
        assert redacted["bomb"] == "<unserializable:_ExplodingReprObj>"

        serialized = json.dumps(redacted)
        for forbidden in (
            "TopSecretPydanticValue",
            "AIzaSySetSecret1234567890123",
            "secret-token-abcdef123456",
            "RootPass888",
            "AIzaSyChainedSecret9876543210",
            "SHOULD_NOT_BE_CALLED",
        ):
            assert forbidden not in serialized

        # Format through StructuredJsonFormatter including chained exc_info and stack_info
        formatter = StructuredJsonFormatter()
        try:
            try:
                raise OSError("postgresql://ro:InnerTrace999@ep-1.neon.tech/neondb")
            except OSError as cause:
                raise RuntimeError("Wrapper AIzaSyOuterTrace123456789012") from cause
        except RuntimeError:
            record = logging.LogRecord(
                name="test.sec",
                level=logging.ERROR,
                pathname=__file__,
                lineno=1,
                msg="Operation failed",
                args=(),
                exc_info=sys.exc_info(),
                sinfo="Stack conninfo=postgresql://ro:StackPass99@h/db",
            )
            line = formatter.format(record)
        parsed = json.loads(line)
        assert "InnerTrace999" not in line
        assert "AIzaSyOuterTrace123456789012" not in line
        assert "StackPass99" not in line
        assert "exception" in parsed
        assert "stack_info" in parsed

    def test_mcp_subprocess_logging_writes_scrubbed_json_to_stderr_and_nothing_to_stdout(self) -> None:
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import logging; "
                    "from app.utils.logging import configure_mcp_subprocess_logging; "
                    "configure_mcp_subprocess_logging('WARNING'); "
                    "logging.getLogger('psycopg.pool').warning("
                    "'error connecting postgresql://ro:StdErrLeak12345@ep-x.neon.tech/db'"
                    ")"
                ),
            ],
            cwd=str(_BACKEND_DIR),
            capture_output=True,
            text=True,
            check=True,
        )
        # Stdout must stay 100% clean for MCP JSON-RPC framing
        assert proc.stdout == ""
        parsed_err = json.loads(proc.stderr.strip())
        assert parsed_err["level"] == "WARNING"
        assert parsed_err["logger"] == "psycopg.pool"
        assert "StdErrLeak12345" not in proc.stderr
        assert "[REDACTED_CREDENTIAL]" in parsed_err["message"]
