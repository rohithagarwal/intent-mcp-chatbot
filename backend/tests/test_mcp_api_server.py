from __future__ import annotations

import asyncio
import datetime
import json
import os
import socket
import ssl
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpcore
import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from pydantic import SecretStr

from app.mcp import (
    MCPClientManager,
    MCPServerConfig,
    MCPToolNotAllowedError,
    build_default_mcp_allowlist,
)
from app.mcp.servers.api_server import (
    APIClientExecutor,
    ApprovedAPIEndpoint,
    SSRFSafeAsyncTransport,
    SSRFValidationError,
    _SSRFSafeNetworkBackend,
    validate_allowed_hosts,
    validate_approved_endpoint,
    validate_public_ip,
)
from app.skills.schemas import CustomerActivityRecord, CustomerProfileRecord, ExecutionContext

_BACKEND_DIR = Path(__file__).resolve().parent.parent


class TestEndpointAllowlistAndSSRFPolicy:
    def test_validates_https_endpoint_and_exact_host_allowlist(self) -> None:
        endpoint = validate_approved_endpoint(
            base_url="https://crm.example.com",
            allowed_hosts=["crm.example.com"],
            endpoint_path="/v1/customers/activity",
        )
        assert endpoint == ApprovedAPIEndpoint(
            scheme="https",
            host="crm.example.com",
            port=443,
            path="/v1/customers/activity",
            url="https://crm.example.com/v1/customers/activity",
        )

    @pytest.mark.parametrize(
        "base_url,allowed_hosts,path",
        [
            ("http://crm.example.com", ["crm.example.com"], "/v1/customers/activity"),
            ("https://127.0.0.1", ["127.0.0.1"], "/v1/customers/activity"),
            ("https://169.254.169.254", ["169.254.169.254"], "/latest/meta-data"),
            ("https://[::1]", ["::1"], "/v1/customers/activity"),
            ("https://crm.example.com", ["*.example.com"], "/v1/customers/activity"),
            ("https://evil.com", ["crm.example.com"], "/v1/customers/activity"),
            ("https://user:pass@crm.example.com", ["crm.example.com"], "/v1/customers/activity"),
            ("https://crm.example.com:8443", ["crm.example.com"], "/v1/customers/activity"),
            ("https://crm.example.com?x=1", ["crm.example.com"], "/v1/customers/activity"),
            ("https://crm.example.com", ["crm.example.com"], "/v1/../admin"),
            ("https://crm.example.com", [], "/v1/customers/activity"),
        ],
    )
    def test_rejects_unsafe_urls_hosts_ips_and_paths(
        self,
        base_url: str,
        allowed_hosts: list[str],
        path: str,
    ) -> None:
        with pytest.raises(SSRFValidationError):
            validate_approved_endpoint(
                base_url=base_url,
                allowed_hosts=allowed_hosts,
                endpoint_path=path,
            )

    @pytest.mark.parametrize(
        "blocked_ip",
        [
            "127.0.0.1",
            "10.0.0.1",
            "172.16.0.10",
            "192.168.1.50",
            "169.254.169.254",
            "100.64.0.1",
            "0.0.0.0",
            "224.0.0.1",
            "::1",
            "::",
            "fe80::1",
            "fe80::1%eth0",
            "fd00:ec2::254",
            "fc00::1",
            "::ffff:127.0.0.1",
            "::ffff:169.254.169.254",
        ],
    )
    def test_rejects_private_loopback_metadata_cgnat_and_mapped_ips(self, blocked_ip: str) -> None:
        with pytest.raises(SSRFValidationError):
            validate_public_ip(blocked_ip)

    def test_accepts_global_public_ipv4_and_ipv6(self) -> None:
        assert validate_public_ip("93.184.216.34") == "93.184.216.34"
        assert validate_public_ip("2606:2800:220:1:248:1893:25c8:1946") == (
            "2606:2800:220:1:248:1893:25c8:1946"
        )


class TestDNSRebindingPinningAndTransport:
    def test_pins_validated_ip_with_single_dns_lookup_and_blocks_mixed_records(self) -> None:
        async def _run() -> None:
            connected_targets: list[tuple[str, int]] = []
            lookup_calls: list[str] = []

            class _SpyStream(httpcore.AsyncNetworkStream):
                async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
                    return b""

                async def write(self, buffer: bytes, timeout: float | None = None) -> None:
                    return None

                async def aclose(self) -> None:
                    return None

            class _SpyInnerBackend(httpcore.AsyncNetworkBackend):
                async def connect_tcp(
                    self,
                    host: str,
                    port: int,
                    timeout: float | None = None,
                    local_address: str | None = None,
                    socket_options: Any = None,
                ) -> httpcore.AsyncNetworkStream:
                    connected_targets.append((host, port))
                    return _SpyStream()

                async def sleep(self, seconds: float) -> None:
                    await asyncio.sleep(seconds)

            def _single_lookup_public(host: str, port: int, family: int, socktype: int) -> list[Any]:
                del port, family, socktype
                lookup_calls.append(host)
                return [
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
                ]

            backend = _SSRFSafeNetworkBackend(
                allowed_hosts=frozenset({"crm.example.com"}),
                resolver=_single_lookup_public,
                inner=_SpyInnerBackend(),
            )
            await backend.connect_tcp("crm.example.com", 443)
            # Resolver invoked once; underlying socket receives exact validated IP literal, NOT hostname
            assert lookup_calls == ["crm.example.com"]
            assert connected_targets == [("93.184.216.34", 443)]

            # Mixed DNS response (one public + one metadata IP) fails before connecting ANY socket
            connected_targets.clear()

            def _mixed_dns(host: str, port: int, family: int, socktype: int) -> list[Any]:
                del host, port, family, socktype
                return [
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443)),
                ]

            mixed_backend = _SSRFSafeNetworkBackend(
                allowed_hosts=frozenset({"crm.example.com"}),
                resolver=_mixed_dns,
                inner=_SpyInnerBackend(),
            )
            with pytest.raises(SSRFValidationError, match="metadata"):
                await mixed_backend.connect_tcp("crm.example.com", 443)
            assert connected_targets == []

            # Unix sockets and non-443 ports blocked
            with pytest.raises(SSRFValidationError):
                await backend.connect_unix_socket("/var/run/docker.sock")
            with pytest.raises(SSRFValidationError):
                await backend.connect_tcp("crm.example.com", 8080)

        asyncio.run(_run())

    def test_ssrf_safe_transport_executes_single_lookup_through_httpcore_pool(self) -> None:
        async def _run() -> None:
            connected_hosts: list[tuple[str, int]] = []
            dns_lookups: list[str] = []

            body = b'{"customer": null, "activities": []}'
            raw_http = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: application/json\r\n"
                + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
                + body
            )

            class _FakeHTTPStream(httpcore.AsyncNetworkStream):
                def __init__(self) -> None:
                    self._pos = 0

                async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
                    del timeout
                    if self._pos >= len(raw_http):
                        return b""
                    chunk = raw_http[self._pos : self._pos + max_bytes]
                    self._pos += len(chunk)
                    return chunk

                async def write(self, buffer: bytes, timeout: float | None = None) -> None:
                    del buffer, timeout
                    return None

                async def aclose(self) -> None:
                    return None

            class _FakeHTTPSInnerBackend(httpcore.AsyncNetworkBackend):
                async def connect_tcp(
                    self,
                    host: str,
                    port: int,
                    timeout: float | None = None,
                    local_address: str | None = None,
                    socket_options: Any = None,
                ) -> httpcore.AsyncNetworkStream:
                    del timeout, local_address, socket_options
                    connected_hosts.append((host, port))
                    return _FakeHTTPStream()

                async def sleep(self, seconds: float) -> None:
                    await asyncio.sleep(seconds)

            def _rebinding_if_called_twice(host: str, port: int, family: int, socktype: int) -> list[Any]:
                del port, family, socktype
                dns_lookups.append(host)
                if len(dns_lookups) == 1:
                    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))]

            # Skip TLS handshake on fake TCP byte stream via http scheme only inside FakeHTTPStream?
            # Verify httpcore transport directly over plain stream or SSL wrapper:
            # Test _FakeHTTPStream.start_tls returning self cleanly.
            class _TLSStubStream(_FakeHTTPStream):
                async def start_tls(
                    self,
                    ssl_context: Any,
                    server_hostname: str | None = None,
                    timeout: float | None = None,
                ) -> httpcore.AsyncNetworkStream:
                    del ssl_context, timeout
                    assert server_hostname == "crm.example.com"
                    return self

                def get_extra_info(self, info: str) -> Any:
                    return None

            class _TLSInner(_FakeHTTPSInnerBackend):
                async def connect_tcp(self, host: str, port: int, **kwargs: Any) -> httpcore.AsyncNetworkStream:
                    connected_hosts.append((host, port))
                    return _TLSStubStream()

            transport = SSRFSafeAsyncTransport(
                allowed_hosts=frozenset({"crm.example.com"}),
                resolver=_rebinding_if_called_twice,
                inner_backend=_TLSInner(),
            )
            endpoint = validate_approved_endpoint(
                base_url="https://crm.example.com",
                allowed_hosts=["crm.example.com"],
                endpoint_path="/v1/customers/activity",
            )
            executor = APIClientExecutor(
                endpoint=endpoint,
                allowed_hosts=frozenset({"crm.example.com"}),
                transport=transport,
            )
            await executor.open()
            try:
                res = await executor.get_customer_activity(customer_name="Acme")
                assert res == {
                    "customer": None,
                    "activities": [],
                    "count": 0,
                    "source": "crm_api:crm.example.com/v1/customers/activity",
                }
                assert dns_lookups == ["crm.example.com"]
                assert connected_hosts == [("93.184.216.34", 443)]
            finally:
                await executor.close()

        asyncio.run(_run())

    def test_real_tls_sni_and_hostname_verification_fail_closed_over_pinned_ip(
        self,
        tmp_path: Path,
    ) -> None:
        def _issue_pki() -> tuple[Path, tuple[Path, Path], tuple[Path, Path], tuple[Path, Path]]:
            now = datetime.datetime.now(datetime.timezone.utc)
            ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test Root CA")])
            ca_cert = (
                x509.CertificateBuilder()
                .subject_name(ca_name)
                .issuer_name(ca_name)
                .public_key(ca_key.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - datetime.timedelta(minutes=5))
                .not_valid_after(now + datetime.timedelta(days=1))
                .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
                .sign(ca_key, hashes.SHA256())
            )
            ca_pem = tmp_path / "ca.pem"
            ca_pem.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))

            def _make_leaf(prefix: str, dns_name: str, *, signer_key: Any, issuer: x509.Name) -> tuple[Path, Path]:
                key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
                subj = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, dns_name)])
                cert = (
                    x509.CertificateBuilder()
                    .subject_name(subj)
                    .issuer_name(issuer)
                    .public_key(key.public_key())
                    .serial_number(x509.random_serial_number())
                    .not_valid_before(now - datetime.timedelta(minutes=5))
                    .not_valid_after(now + datetime.timedelta(days=1))
                    .add_extension(x509.SubjectAlternativeName([x509.DNSName(dns_name)]), critical=False)
                    .sign(signer_key, hashes.SHA256())
                )
                cert_path = tmp_path / f"{prefix}.crt"
                key_path = tmp_path / f"{prefix}.key"
                cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
                key_path.write_bytes(
                    key.private_bytes(
                        encoding=serialization.Encoding.PEM,
                        format=serialization.PrivateFormat.TraditionalOpenSSL,
                        encryption_algorithm=serialization.NoEncryption(),
                    )
                )
                return cert_path, key_path

            valid_leaf = _make_leaf("valid", "crm.example.com", signer_key=ca_key, issuer=ca_name)
            wrong_host_leaf = _make_leaf("wrong_host", "evil.example.com", signer_key=ca_key, issuer=ca_name)
            rogue_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            untrusted_leaf = _make_leaf(
                "untrusted",
                "crm.example.com",
                signer_key=rogue_key,
                issuer=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Rogue CA")]),
            )
            return ca_pem, valid_leaf, wrong_host_leaf, untrusted_leaf

        ca_pem, valid_leaf, wrong_host_leaf, untrusted_leaf = _issue_pki()

        async def _run_case(cert_pair: tuple[Path, Path]) -> tuple[dict[str, Any], list[tuple[str, int]], list[str | None]]:
            observed_sni: list[str | None] = []
            tcp_targets: list[tuple[str, int]] = []

            server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server_ctx.load_cert_chain(certfile=str(cert_pair[0]), keyfile=str(cert_pair[1]))

            def _on_sni(_sock: ssl.SSLSocket, server_name: str | None, _ctx: ssl.SSLContext) -> None:
                observed_sni.append(server_name)

            server_ctx.sni_callback = _on_sni

            async def _handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
                try:
                    await reader.readuntil(b"\r\n\r\n")
                    body = b'{"customer": null, "activities": []}'
                    writer.write(
                        b"HTTP/1.1 200 OK\r\n"
                        b"Content-Type: application/json\r\n"
                        b"Connection: close\r\n"
                        + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
                        + body
                    )
                    await writer.drain()
                finally:
                    writer.close()
                    await writer.wait_closed()

            server = await asyncio.start_server(_handle_client, "127.0.0.1", 0, ssl=server_ctx)
            listen_port = int(server.sockets[0].getsockname()[1])

            class _LocalBridgeBackend(httpcore.AsyncNetworkBackend):
                def __init__(self) -> None:
                    self._real = httpcore.AnyIOBackend()

                async def connect_tcp(
                    self,
                    host: str,
                    port: int,
                    timeout: float | None = None,
                    local_address: str | None = None,
                    socket_options: Any = None,
                ) -> httpcore.AsyncNetworkStream:
                    tcp_targets.append((host, port))
                    return await self._real.connect_tcp(
                        "127.0.0.1",
                        listen_port,
                        timeout=timeout,
                        local_address=local_address,
                        socket_options=socket_options,
                    )

                async def sleep(self, seconds: float) -> None:
                    await self._real.sleep(seconds)

            client_ssl = ssl.create_default_context(cafile=str(ca_pem))
            transport = SSRFSafeAsyncTransport(
                allowed_hosts=frozenset({"crm.example.com"}),
                resolver=lambda *_args: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
                inner_backend=_LocalBridgeBackend(),
                ssl_context=client_ssl,
            )
            endpoint = validate_approved_endpoint(
                base_url="https://crm.example.com",
                allowed_hosts=["crm.example.com"],
                endpoint_path="/v1/customers/activity",
            )
            executor = APIClientExecutor(
                endpoint=endpoint,
                allowed_hosts=frozenset({"crm.example.com"}),
                transport=transport,
            )
            try:
                await executor.open()
                res = await executor.get_customer_activity(customer_name="Acme")
                return res, tcp_targets, observed_sni
            finally:
                await executor.close()
                server.close()
                await server.wait_closed()

        async def _verify_all() -> None:
            # 1. Valid CA-signed cert for crm.example.com succeeds over pinned IP 93.184.216.34 with SNI=crm.example.com
            ok_res, targets, sni = await _run_case(valid_leaf)
            assert ok_res["count"] == 0
            assert targets == [("93.184.216.34", 443)]
            assert sni == ["crm.example.com"]

            # 2. Wrong hostname SAN (evil.example.com) fails closed during TLS hostname verification
            with pytest.raises(RuntimeError, match="SSLCertVerificationError|certificate verify failed"):
                await _run_case(wrong_host_leaf)

            # 3. Untrusted self-signed cert fails closed during CA trust verification
            with pytest.raises(RuntimeError, match="SSLCertVerificationError|certificate verify failed"):
                await _run_case(untrusted_leaf)

        asyncio.run(_verify_all())


class TestAPIClientExecutionAndSecurity:
    def _build_endpoint(self) -> ApprovedAPIEndpoint:
        return validate_approved_endpoint(
            base_url="https://crm.example.com",
            allowed_hosts=["crm.example.com"],
            endpoint_path="/v1/customers/activity",
        )

    def test_valid_response_redirects_blocked_oversized_and_schema_validation(self) -> None:
        async def _run() -> None:
            endpoint = self._build_endpoint()
            captured_urls: list[str] = []
            mode = {"value": "ok"}

            def _handler(request: httpx.Request) -> httpx.Response:
                captured_urls.append(str(request.url))
                assert request.headers.get("Authorization") == "Bearer api-secret-token-123"
                if mode["value"] == "ok":
                    return httpx.Response(
                        200,
                        json={
                            "customer": {
                                "customer_id": "CUST-501",
                                "customer_name": "Acme Corp",
                                "tier": "Enterprise",
                                "account_manager": "Ananya Rao",
                                "status": "Active",
                                "is_synthetic": True,
                            },
                            "activities": [
                                {
                                    "activity_id": "ACT-901",
                                    "date": "2026-12-01",
                                    "activity_type": "Executive Review",
                                    "summary": "Reviewed Q1 onboarding targets.",
                                    "is_synthetic": True,
                                }
                            ],
                        },
                    )
                if mode["value"] == "redirect":
                    return httpx.Response(
                        302,
                        headers={"Location": "http://169.254.169.254/latest/meta-data"},
                    )
                if mode["value"] == "oversized":
                    return httpx.Response(200, content=b'{"customer": null, "activities": [' + b" " * 3000 + b"]}")
                if mode["value"] == "bad_schema":
                    return httpx.Response(200, json={"unexpected": "field"})
                return httpx.Response(500, text="Bearer api-secret-token-123 upstream failure")

            executor = APIClientExecutor(
                endpoint=endpoint,
                allowed_hosts=frozenset({"crm.example.com"}),
                max_response_bytes=1024,
                auth_token=SecretStr("api-secret-token-123"),
                transport=httpx.MockTransport(_handler),
            )
            await executor.open()
            try:
                ok_res = await executor.get_customer_activity(customer_name="Acme Corp")
                assert ok_res["customer"]["customer_id"] == "CUST-501"
                assert ok_res["count"] == 1
                assert "customer_name=Acme+Corp" in captured_urls[-1]

                mode["value"] = "redirect"
                with pytest.raises(SSRFValidationError, match="redirects are disabled"):
                    await executor.get_customer_activity(customer_name="Acme Corp")

                mode["value"] = "oversized"
                with pytest.raises(RuntimeError, match="byte limit"):
                    await executor.get_customer_activity(customer_name="Acme Corp")

                mode["value"] = "bad_schema"
                with pytest.raises(ValueError, match="invalid customer activity schema"):
                    await executor.get_customer_activity(customer_name="Acme Corp")

                mode["value"] = "error"
                with pytest.raises(RuntimeError) as err_exc:
                    await executor.get_customer_activity(customer_name="Acme Corp")
                assert "api-secret-token-123" not in str(err_exc.value)

                # Invalid input rejected before transport call
                before = len(captured_urls)
                with pytest.raises(ValueError, match="exceeds 100"):
                    await executor.get_customer_activity(customer_name="x" * 101)
                with pytest.raises(ValueError, match="control characters"):
                    await executor.get_customer_activity(customer_name="Acme\nHost: evil.com")
                assert len(captured_urls) == before
            finally:
                await executor.close()

        asyncio.run(_run())


class TestAPIMCPServerStdioE2E:
    def test_api_server_stdio_roundtrip_and_permission_enforcement(self, tmp_path: Path) -> None:
        harness = tmp_path / "run_api_mcp_harness.py"
        harness.write_text(
            """
import sys
from pathlib import Path
import httpx

BACKEND_DIR = Path(r"%s")
sys.path.insert(0, str(BACKEND_DIR))

from app.mcp.servers.api_server import (
    APIClientExecutor,
    create_api_mcp_server,
    validate_approved_endpoint,
)

def _handler(request: httpx.Request) -> httpx.Response:
    assert request.url.host == "crm.example.com"
    assert request.url.path == "/v1/customers/activity"
    return httpx.Response(
        200,
        json={
            "customer": {
                "customer_id": "CUST-501",
                "customer_name": "Acme Corp",
                "tier": "Enterprise",
                "account_manager": "Ananya Rao",
                "status": "Active",
                "is_synthetic": True,
            },
            "activities": [
                {
                    "activity_id": "ACT-901",
                    "date": "2026-12-01",
                    "activity_type": "Executive Review",
                    "summary": "Reviewed Q1 onboarding milestones.",
                    "is_synthetic": True,
                }
            ],
        },
    )

endpoint = validate_approved_endpoint(
    base_url="https://crm.example.com",
    allowed_hosts=["crm.example.com"],
    endpoint_path="/v1/customers/activity",
)
executor = APIClientExecutor(
    endpoint=endpoint,
    allowed_hosts=frozenset({"crm.example.com"}),
    transport=httpx.MockTransport(_handler),
)
create_api_mcp_server(executor).run(transport="stdio")
"""
            % str(_BACKEND_DIR),
            encoding="utf-8",
        )

        async def _run() -> None:
            manager = MCPClientManager(
                servers=[
                    MCPServerConfig(
                        name="api_server",
                        command=sys.executable,
                        args=(str(harness),),
                    )
                ],
                allowlist=build_default_mcp_allowlist(),
            )
            await manager.startup()
            try:
                discovered = {d.name for d in manager.list_discovered_tools()["api_server"]}
                assert discovered == {"api_get_customer_activity"}

                # Deny-by-default blocks caller missing api:read
                with pytest.raises(MCPToolNotAllowedError):
                    await manager.call_tool(
                        "api_server",
                        "api_get_customer_activity",
                        {"customer_name": "Acme Corp"},
                        ExecutionContext(request_id="no-api", granted_permissions=frozenset(["db:read"])),
                    )

                ctx = ExecutionContext(request_id="api-e2e", granted_permissions=frozenset(["api:read"]))
                res = await manager.call_tool(
                    "api_server",
                    "api_get_customer_activity",
                    {"customer_name": "Acme Corp"},
                    ctx,
                )
                profile = CustomerProfileRecord.model_validate(res.data["customer"])
                activities = [CustomerActivityRecord.model_validate(a) for a in res.data["activities"]]
                assert profile.customer_id == "CUST-501"
                assert activities[0].activity_id == "ACT-901"
            finally:
                await manager.shutdown()

        asyncio.run(_run())

    def test_entrypoint_rejects_unallowlisted_or_http_url_without_secret_leak(self) -> None:
        env = {
            "PATH": os.environ.get("PATH", ""),
            "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
            "MCP_API_BASE_URL": "http://crm.example.com",
            "MCP_API_ALLOWED_HOSTS": "crm.example.com",
            "MCP_API_AUTH_TOKEN": "TopSecretAPIToken999",
        }
        proc = subprocess.run(
            [sys.executable, "-m", "app.mcp.servers.api_server"],
            cwd=str(_BACKEND_DIR),
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert proc.returncode != 0
        assert "https://" in proc.stderr
        assert "TopSecretAPIToken999" not in proc.stderr
