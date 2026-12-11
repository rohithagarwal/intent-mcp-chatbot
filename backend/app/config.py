"""Application configuration loaded from environment variables and .env."""

from functools import lru_cache
import ipaddress
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_BACKEND_DIR = Path(__file__).resolve().parent.parent
EMBEDDING_DIMENSIONS = 1536
# Conservative application safety margin below gemini-embedding-001's advertised
# 2048-token maximum to leave headroom for internal tokens and avoid silent shortening.
EMBEDDING_MAX_INPUT_TOKENS = 2000


class Settings(BaseSettings):
    """Validated runtime configuration for the FastAPI backend."""

    app_name: str = Field(default="Intent-Based AI Chatbot with MCP", min_length=1)
    app_version: str = Field(default="0.1.0", min_length=1)
    app_env: Literal["development", "staging", "production", "test"] = "development"
    debug: bool = False
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"

    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)
    cors_origins: list[str] = Field(
        default_factory=lambda: ["http://localhost:5173", "http://127.0.0.1:5173"]
    )
    max_request_body_bytes: int = Field(default=32_768, ge=4_096, le=1_048_576)
    max_concurrent_agent_requests: int = Field(default=8, ge=1, le=64)
    max_concurrent_intent_requests: int = Field(default=16, ge=1, le=128)
    max_concurrent_llm_requests: int = Field(default=12, ge=1, le=64)
    mcp_max_pending_calls_per_server: int = Field(default=32, ge=4, le=256)
    agent_request_timeout_seconds: float = Field(default=120.0, ge=10.0, le=300.0)
    intent_request_timeout_seconds: float = Field(default=45.0, ge=5.0, le=120.0)
    https_enforced: bool = Field(default=False)
    hsts_include_subdomains: bool = Field(default=False)
    trusted_proxy_ips: list[str] = Field(default_factory=list)
    expose_docs_in_production: bool = Field(default=False)
    expose_intent_detect_in_production: bool = Field(default=True)
    readiness_diagnostic_token: SecretStr | None = Field(default=None)

    # Phase 2: LLM Provider Configuration
    llm_provider: str = Field(default="gemini", min_length=1)
    llm_model: str = Field(default="gemini-3.5-flash-lite", min_length=1)
    gemini_api_key: SecretStr | None = Field(default=None)
    llm_timeout_seconds: float = Field(default=30.0, gt=0.0, le=300.0)
    llm_max_retries: int = Field(default=2, ge=0, le=5)
    llm_retry_on_rate_limit: bool = Field(default=True)
    llm_retry_base_delay_seconds: float = Field(default=0.5, ge=0.0, le=30.0)
    llm_retry_max_delay_seconds: float = Field(default=8.0, ge=0.0, le=60.0)
    llm_operation_limiter_enabled: bool = Field(default=False)
    llm_generation_rpm: int = Field(default=12, ge=1, le=600)
    llm_embedding_rpm: int = Field(default=20, ge=1, le=600)
    llm_temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    llm_max_output_tokens: int = Field(default=1024, ge=1, le=65536)

    # Phase 7 Stage 7B: Gemini Embedding & Vector Retrieval Configuration
    embedding_model: str = Field(default="gemini-embedding-001", min_length=1)
    embedding_dimensions: Literal[1536] = 1536
    # 2000 is our conservative safety limit below the advertised 2048-token model ceiling.
    embedding_max_input_tokens: Literal[2000] = 2000
    embedding_batch_size: int = Field(default=32, ge=1, le=100)
    embedding_timeout_seconds: float = Field(default=30.0, gt=0.0, le=300.0)
    retrieval_vector_candidate_limit: int = Field(default=25, ge=1, le=100)
    retrieval_semantic_enabled: bool = Field(default=True)
    retrieval_include_synthetic: bool | None = Field(default=None)
    retrieval_semantic_weight: float = Field(default=0.70, ge=0.0, le=1.0)
    retrieval_lexical_weight: float = Field(default=0.30, ge=0.0, le=1.0)

    # Phase 3: Intent Detection Configuration
    intent_min_confidence: float = Field(default=0.55, ge=0.0, le=1.0)
    intent_llm_temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    intent_max_query_length: int = Field(default=4000, ge=1, le=20000)

    # Phase 4: Skill-Based Agent Permissions & Skill Lifecycle Configuration
    agent_granted_permissions: list[str] = Field(default_factory=list)
    agent_demo_permissions: list[str] = Field(default_factory=list)
    agent_synthesis_temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    skills_enabled: list[str] | None = Field(default=None)
    skills_disabled: list[str] = Field(default_factory=list)

    # Report Generation & Artifact Storage Configuration
    reports_artifact_dir: str | None = Field(default=None)
    reports_max_artifacts: int = Field(default=200, ge=10, le=5000)
    reports_ttl_seconds: float = Field(default=3600.0, ge=60.0, le=86400.0)
    email_database_path: str | None = None
    email_database_url: SecretStr | None = None
    email_production_enabled: bool = False
    email_artifact_bucket: str | None = None
    aws_access_key_id: SecretStr | None = None
    aws_secret_access_key: SecretStr | None = None
    aws_endpoint_url_s3: str | None = None
    aws_region: str | None = None
    oidc_issuer: str | None = None
    oidc_audience: str | None = None
    oidc_jwks_url: str | None = None
    demo_session_enabled: bool = False
    demo_session_secret: SecretStr | None = None
    demo_session_ttl_seconds: int = Field(default=7200, ge=300, le=86400)

    # Phase 5: Neon PostgreSQL & MCP Server Settings
    mcp_enabled: bool = Field(default=False)
    allow_synthetic_providers_in_production: bool = Field(default=False)
    mcp_startup_timeout_seconds: float = Field(default=30.0, ge=1.0, le=60.0)
    mcp_tool_timeout_seconds: float = Field(default=20.0, ge=1.0, le=120.0)
    mcp_database_url: SecretStr | None = Field(default=None)
    neon_admin_database_url: SecretStr | None = Field(default=None)
    mcp_db_statement_timeout_ms: int = Field(default=5000, ge=500, le=30000)
    mcp_db_max_rows: int = Field(default=50, ge=1, le=200)
    mcp_db_pool_min_size: int = Field(default=1, ge=1, le=10)
    mcp_db_pool_max_size: int = Field(default=5, ge=1, le=20)
    mcp_db_acquire_timeout_seconds: float = Field(default=10.0, ge=0.5, le=60.0)

    # Phase 5 Stage 5C: REST API & Document MCP Server Settings
    mcp_api_enabled: bool = Field(default=False)
    mcp_api_base_url: str | None = Field(default=None)
    mcp_api_allowed_hosts: list[str] = Field(default_factory=list)
    mcp_api_endpoint_path: str = Field(default="/v1/customers/activity")
    mcp_api_timeout_seconds: float = Field(default=5.0, ge=0.5, le=30.0)
    mcp_api_max_response_bytes: int = Field(default=131_072, ge=1024, le=262_144)
    mcp_api_auth_token: SecretStr | None = Field(default=None)
    mcp_docs_root_dir: str = Field(default=str(_BACKEND_DIR / "data" / "documents"))
    mcp_docs_max_file_bytes: int = Field(default=262_144, ge=1024, le=1_048_576)
    mcp_docs_max_excerpts: int = Field(default=10, ge=1, le=50)
    mcp_docs_max_pages: int = Field(default=100, ge=1, le=500)
    retrieval_chunk_size_chars: int = Field(default=900, ge=200, le=4000)
    retrieval_chunk_overlap_chars: int = Field(default=150, ge=0, le=1000)

    # Phase 6: Guardrails & Security Policy Configuration
    guardrails_fail_closed: bool = Field(default=True)
    guardrails_pii_redaction_enabled: bool = Field(default=True)
    guardrails_expose_synthetic_demo_in_dev: bool = Field(default=True)
    guardrails_mask_synthetic_demo_in_production: bool = Field(default=True)
    guardrails_strict_grounding_enabled: bool = Field(default=True)
    guardrails_retrieval_sanitization_enabled: bool = Field(default=True)
    guardrails_max_retrieved_chars_total: int = Field(default=24_000, ge=2048, le=200_000)
    guardrails_llm_classifier_enabled: bool = Field(default=False)

    # Stage 10B-1: Public Demo Abuse Protection (Turnstile + Per-IP Rate Limiter)
    turnstile_enabled: bool = Field(default=False)
    turnstile_secret_key: SecretStr | None = Field(default=None)
    turnstile_allowed_hostnames: list[str] = Field(default_factory=list)
    turnstile_expected_action: str | None = Field(default=None)
    turnstile_timeout_seconds: float = Field(default=5.0, gt=0.0, le=30.0)
    turnstile_max_concurrent_verifications: int = Field(default=8, ge=1, le=64)
    turnstile_siteverify_url: str = Field(
        default="https://challenges.cloudflare.com/turnstile/v0/siteverify"
    )
    rate_limit_enabled: bool = Field(default=False)
    rate_limit_requests_per_minute: int = Field(default=10, ge=1, le=600)
    rate_limit_burst: int = Field(default=4, ge=1, le=100)
    global_rate_limit_enabled: bool = Field(default=False)
    global_rate_limit_rpm: int = Field(default=3, ge=1, le=600)
    global_daily_request_limit: int = Field(default=100, ge=1, le=50_000)

    model_config = SettingsConfigDict(
        env_file=str(_BACKEND_DIR / ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    @field_validator("log_level", mode="before")
    @classmethod
    def normalize_log_level(cls, value: str) -> str:
        """Normalize log level names to uppercase before Literal validation."""
        if isinstance(value, str):
            return value.strip().upper()
        return value

    @field_validator("llm_provider", mode="before")
    @classmethod
    def normalize_llm_provider(cls, value: str) -> str:
        """Normalize provider identifiers to lowercase."""
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator(
        "gemini_api_key",
        "mcp_database_url",
        "neon_admin_database_url",
        "mcp_api_auth_token",
        "email_database_url",
        "aws_access_key_id",
        "aws_secret_access_key",
        "turnstile_secret_key",
        "readiness_diagnostic_token",
        "demo_session_secret",
        mode="before",
    )
    @classmethod
    def normalize_empty_secret(cls, value: str | SecretStr | None) -> str | SecretStr | None:
        """Treat blank API key strings from .env as unset (None)."""
        if isinstance(value, str) and not value.strip():
            return None
        if isinstance(value, SecretStr) and not value.get_secret_value().strip():
            return None
        return value

    @model_validator(mode="after")
    def validate_oidc_configuration(self) -> "Settings":
        oidc_fields = (self.oidc_issuer, self.oidc_audience, self.oidc_jwks_url)
        if any(oidc_fields) and not all(oidc_fields):
            raise ValueError("OIDC_ISSUER, OIDC_AUDIENCE, and OIDC_JWKS_URL must be configured together.")
        if self.oidc_issuer and self.oidc_jwks_url:
            issuer_url = urlparse(self.oidc_issuer)
            jwks_url = urlparse(self.oidc_jwks_url)
            if not issuer_url.netloc or issuer_url.scheme not in {"https", "http"}:
                raise ValueError("OIDC_ISSUER must be an absolute HTTP(S) URL.")
            if not jwks_url.netloc or jwks_url.scheme not in {"https", "http"}:
                raise ValueError("OIDC_JWKS_URL must be an absolute HTTP(S) URL.")
            if self.app_env == "production" and (issuer_url.scheme != "https" or jwks_url.scheme != "https"):
                raise ValueError("Production OIDC issuer and JWKS URLs must use HTTPS.")
        if self.demo_session_enabled and self.app_env == "production" and self.demo_session_secret is None:
            raise ValueError("DEMO_SESSION_SECRET is required when DEMO_SESSION_ENABLED=true in production.")
        if self.email_production_enabled:
            if self.app_env != "production":
                raise ValueError("EMAIL_PRODUCTION_ENABLED may only be enabled in production.")
            if self.email_database_url is None:
                raise ValueError("EMAIL_DATABASE_URL is required to enable production email operations.")
            if not all(oidc_fields) and not self.demo_session_enabled:
                raise ValueError("OIDC or DEMO_SESSION_ENABLED=true is required to enable production email operations.")
            if not all((self.email_artifact_bucket, self.aws_access_key_id, self.aws_secret_access_key, self.aws_endpoint_url_s3, self.aws_region)):
                raise ValueError("Private durable report artifact storage must be configured before enabling production email operations.")
        return self


    @field_validator("mcp_api_base_url", mode="before")
    @classmethod
    def normalize_empty_url(cls, value: str | None) -> str | None:
        """Treat blank optional URL strings as unset (None)."""
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("agent_granted_permissions", "agent_demo_permissions", mode="before")
    @classmethod
    def normalize_permission_list(cls, value: object) -> object:
        """Strip and filter blank permission strings."""
        if isinstance(value, list):
            return [str(item).strip() for item in value if str(item).strip()]
        return value

    @field_validator("cors_origins", mode="before")
    @classmethod
    def normalize_cors_origins(cls, value: object) -> object:
        """Strip whitespace from configured CORS origins."""
        if isinstance(value, list):
            return [str(item).strip() for item in value if str(item).strip()]
        return value

    @field_validator("trusted_proxy_ips", mode="before")
    @classmethod
    def validate_trusted_proxy_ips(cls, value: object) -> object:
        """Validate trusted reverse-proxy IPs/CIDRs used for X-Forwarded-Proto checks."""
        if isinstance(value, list):
            normalized: list[str] = []
            for item in value:
                cleaned = str(item).strip()
                if not cleaned:
                    continue
                ipaddress.ip_network(cleaned, strict=False)
                normalized.append(cleaned)
            return normalized
        return value

    @field_validator(
        "skills_enabled",
        "skills_disabled",
        "mcp_api_allowed_hosts",
        "turnstile_allowed_hostnames",
        mode="before",
    )
    @classmethod
    def normalize_skill_name_lists(cls, value: object) -> object:
        """Normalize configured skill identifiers to lowercase."""
        if value is None:
            return None
        if isinstance(value, list):
            return [str(item).strip().lower() for item in value if str(item).strip()]
        return value

    @model_validator(mode="after")
    def validate_production_guardrails(self) -> "Settings":
        """Disallow weakening critical guardrail flags when running in production."""
        if self.app_env == "production":
            if self.debug:
                raise ValueError("DEBUG=true is not permitted when APP_ENV=production.")
            if any("*" in origin for origin in self.cors_origins):
                raise ValueError(
                    "Wildcard CORS_ORIGINS ('*') is not permitted when APP_ENV=production."
                )
        if (
            self.hsts_include_subdomains
            and not self.https_enforced
            and not self.trusted_proxy_ips
        ):
            raise ValueError(
                "HSTS_INCLUDE_SUBDOMAINS=true requires HTTPS_ENFORCED=true or TRUSTED_PROXY_IPS configured."
            )
        if self.app_env == "production":
            if (
                not self.guardrails_fail_closed
                or not self.guardrails_pii_redaction_enabled
                or not self.guardrails_retrieval_sanitization_enabled
                or not self.guardrails_strict_grounding_enabled
                or not self.guardrails_mask_synthetic_demo_in_production
            ):
                raise ValueError(
                    "Critical Phase 6 guardrails (fail-closed, PII redaction, retrieval "
                    "sanitization, strict grounding, and production synthetic masking) "
                    "cannot be disabled in production."
                )
        if self.retrieval_chunk_overlap_chars >= self.retrieval_chunk_size_chars:
            raise ValueError(
                "retrieval_chunk_overlap_chars must be strictly less than retrieval_chunk_size_chars."
            )
        if (self.retrieval_semantic_weight + self.retrieval_lexical_weight) <= 0.0:
            raise ValueError(
                "retrieval_semantic_weight + retrieval_lexical_weight must be greater than 0."
            )
        if (
            self.app_env == "production"
            and self.retrieval_include_synthetic is True
            and not self.allow_synthetic_providers_in_production
        ):
            raise ValueError(
                "RETRIEVAL_INCLUDE_SYNTHETIC=true requires ALLOW_SYNTHETIC_PROVIDERS_IN_PRODUCTION=true in production."
            )
        if self.turnstile_enabled and self.turnstile_secret_key is None:
            raise ValueError(
                "TURNSTILE_SECRET_KEY is required when TURNSTILE_ENABLED=true."
            )
        # Preserve backward compatibility when CRM URL is configured and MCP_API_ENABLED was omitted;
        # default remains False whenever CRM is unconfigured.
        if "mcp_api_enabled" not in self.model_fields_set and self.mcp_api_base_url is not None:
            self.mcp_api_enabled = True
        return self

    def resolve_retrieval_include_synthetic(self) -> bool:
        """Determine whether synthetic documents are permitted in retrieval results."""
        if self.app_env == "production":
            if self.debug:
                raise ValueError("DEBUG=true is not permitted when APP_ENV=production.")
            if any("*" in origin for origin in self.cors_origins):
                raise ValueError(
                    "Wildcard CORS_ORIGINS ('*') is not permitted when APP_ENV=production."
                )
        if (
            self.hsts_include_subdomains
            and not self.https_enforced
            and not self.trusted_proxy_ips
        ):
            raise ValueError(
                "HSTS_INCLUDE_SUBDOMAINS=true requires HTTPS_ENFORCED=true or TRUSTED_PROXY_IPS configured."
            )
        if self.app_env == "production":
            if self.retrieval_include_synthetic is True and not self.allow_synthetic_providers_in_production:
                raise ValueError(
                    "RETRIEVAL_INCLUDE_SYNTHETIC=true requires ALLOW_SYNTHETIC_PROVIDERS_IN_PRODUCTION=true in production."
                )
            return bool(self.retrieval_include_synthetic) if self.allow_synthetic_providers_in_production else False
        return True if self.retrieval_include_synthetic is None else bool(self.retrieval_include_synthetic)

    def resolve_agent_permissions(self) -> frozenset[str]:
        """Return active trusted permissions; demo permissions apply ONLY in development."""
        permissions = {p.strip() for p in self.agent_granted_permissions if p.strip()}
        if self.app_env == "development":
            permissions.update(p.strip() for p in self.agent_demo_permissions if p.strip())
        return frozenset(permissions)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return a cached Settings instance for dependency injection."""
    return Settings()
