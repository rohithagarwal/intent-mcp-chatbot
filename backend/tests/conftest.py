"""Shared pytest fixtures isolating unit tests from local developer backend/.env files."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from app.config import Settings, get_settings

_ISOLATED_DEV_ENV_KEYS = (
    "GEMINI_API_KEY",
    "MCP_DATABASE_URL",
    "NEON_ADMIN_DATABASE_URL",
    "MCP_API_ENABLED",
    "MCP_API_BASE_URL",
    "MCP_API_ALLOWED_HOSTS",
    "MCP_API_AUTH_TOKEN",
    "MCP_ENABLED",
    "MCP_STARTUP_TIMEOUT_SECONDS",
    "MCP_TOOL_TIMEOUT_SECONDS",
    "MCP_DB_ACQUIRE_TIMEOUT_SECONDS",
)


@pytest.fixture(autouse=True)
def isolate_settings_from_local_dotenv(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    """Ensure non-integration tests do not read developer credentials from backend/.env.

    Tests marked `@pytest.mark.integration` retain live `.env` and environment access.
    Explicit overrides (`monkeypatch.setenv(...)`, `Settings(_env_file=...)`, or constructor kwargs)
    inside individual tests continue to take precedence.
    """
    if request.node.get_closest_marker("integration") is not None:
        yield
        return

    monkeypatch.setitem(Settings.model_config, "env_file", None)
    for env_key in _ISOLATED_DEV_ENV_KEYS:
        monkeypatch.delenv(env_key, raising=False)
    get_settings.cache_clear()
    try:
        yield
    finally:
        get_settings.cache_clear()
