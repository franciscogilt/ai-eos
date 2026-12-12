"""Process configuration from environment variables (and `.env` locally).

Fails fast: a missing required value or an unsafe combination raises at startup,
never at first use.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from pydantic import AnyHttpUrl, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from aieos.core.dburl import url_from_parts

Environment = Literal["local", "test", "staging", "production"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", frozen=True)

    @model_validator(mode="before")
    @classmethod
    def _database_url_from_parts(cls, data: Any) -> Any:
        if isinstance(data, dict) and not data.get("database_url"):
            built = url_from_parts("DB")
            if built:
                data = {**data, "database_url": built}
        return data

    environment: Environment = "local"

    # Runtime database connection: a member of aieos_app, never the table owner.
    # DATABASE_URL, or on AWS the DB_HOST/DB_NAME/DB_USER/DB_PASSWORD parts (see core/dburl.py).
    database_url: SecretStr
    db_pool_size: int = Field(default=5, ge=1, le=50)
    db_max_overflow: int = Field(default=5, ge=0, le=50)
    db_statement_timeout_ms: int = Field(default=15_000, ge=100, le=300_000)

    # OIDC token verification. Exactly one key source: a JWKS URL, or (local/test only) a JWKS file.
    oidc_issuer: str = Field(min_length=1)
    oidc_audience: str = Field(min_length=1)
    # "aud" (standard). "client_id" for Amazon Cognito access tokens, which have no aud claim.
    oidc_audience_claim: Literal["aud", "client_id"] = "aud"
    oidc_jwks_url: AnyHttpUrl | None = None
    oidc_jwks_path: Path | None = None
    oidc_algorithms: tuple[str, ...] = ("RS256", "ES256")
    # Web dashboard (/ui): public OIDC client for the authorization-code + PKCE flow. Without a client id
    # the dashboard offers only pasting a token (development).
    oidc_ui_client_id: str | None = None
    # With Amazon Cognito: the API creates invited users in this pool (cognito-idp:AdminCreateUser).
    cognito_user_pool_id: str | None = None
    oidc_ui_scopes: str = "openid profile email"
    oidc_ui_audience: str | None = None  # sent as `audience` to IdPs that need it (e.g. Auth0)
    oidc_ui_extra_origins: str = ""  # comma-separated, e.g. a token endpoint on another host

    api_host: str = "127.0.0.1"
    api_port: int = Field(default=8000, ge=1, le=65_535)

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_json: bool = True

    otel_exporter_otlp_endpoint: str | None = None
    otel_service_name: str = "aieos-api"

    # "disabled" serves everything except workflow start/signal routes (503). Tests and local API-only runs.
    orchestrator_mode: Literal["temporal", "disabled"] = "temporal"

    @model_validator(mode="after")
    def _validate(self) -> Settings:
        if (self.oidc_jwks_url is None) == (self.oidc_jwks_path is None):
            raise ValueError("set exactly one of OIDC_JWKS_URL or OIDC_JWKS_PATH")
        if self.oidc_jwks_path is not None and self.environment not in ("local", "test"):
            raise ValueError("OIDC_JWKS_PATH is only allowed when ENVIRONMENT is local or test")
        if self.environment in ("staging", "production"):
            if not self.oidc_issuer.startswith("https://"):
                raise ValueError("OIDC_ISSUER must use https outside local/test")
            if self.oidc_jwks_url is not None and self.oidc_jwks_url.scheme != "https":
                raise ValueError("OIDC_JWKS_URL must use https outside local/test")
        if not self.oidc_algorithms:
            raise ValueError("OIDC_ALGORITHMS must not be empty")
        disallowed = [a for a in self.oidc_algorithms if a.lower() == "none" or a.upper().startswith("HS")]
        if disallowed:
            # Symmetric algorithms would let anyone holding the public JWKS forge tokens.
            raise ValueError(f"disallowed JWT algorithms: {disallowed}")
        return self


class StorageSettings(BaseSettings):
    """Artifact storage. In AWS, credentials come from the task role (no keys here)."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore", frozen=True)

    s3_artifact_bucket: str = Field(min_length=3, max_length=63)
    s3_region: str = "us-east-1"
    s3_endpoint_url: str | None = None  # local S3-compatible store only
    s3_force_path_style: bool = False
    s3_kms_key_id: str | None = None  # SSE-KMS key; bucket default encryption applies when unset
    # Static keys for the local S3-compatible store. Leave unset in AWS.
    s3_access_key_id: SecretStr | None = None
    s3_secret_access_key: SecretStr | None = None
    artifact_max_bytes: int = Field(default=100 * 1024 * 1024, gt=0, le=5 * 1024**3)
    presign_ttl_seconds: int = Field(default=300, ge=1, le=900)


class ModelRoutingSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", frozen=True)

    model_routing_path: Path = Path("engineering/model-routing.yaml")


class TemporalSettings(BaseSettings):
    """Temporal connection. Local: the dev server. AWS: Temporal Cloud with an API key."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore", frozen=True)

    temporal_address: str = "127.0.0.1:7233"
    temporal_namespace: str = "aieos-local"
    temporal_api_key: SecretStr | None = None
    temporal_tls: bool = False


class NotificationSettings(BaseSettings):
    """Email notifications, sent by the gateway worker. "log" writes them to the log (local)."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore", frozen=True)

    notify_backend: Literal["none", "log", "ses"] = "none"
    notify_from: str | None = None  # a verified SES sender identity
    public_url: str | None = None  # where the dashboard is served, for links in the emails
    notify_max_attempts: int = Field(default=5, ge=1, le=20)

    @model_validator(mode="after")
    def _check(self) -> NotificationSettings:
        if self.notify_backend == "ses" and not (self.notify_from and "@" in self.notify_from):
            raise ValueError("NOTIFY_FROM (a verified sender address) is required with NOTIFY_BACKEND=ses")
        if self.public_url is not None and not self.public_url.startswith(
            ("https://", "http://127.0.0.1", "http://localhost")
        ):
            raise ValueError("PUBLIC_URL must be https (or a local address)")
        return self


class SandboxSettings(BaseSettings):
    """Code-execution sandboxes. `docker` for local development and CI; `fargate` on AWS (one ECS task per
    sandbox, see sandbox/fargate.py)."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore", frozen=True)

    sandbox_backend: Literal["disabled", "docker", "fargate"] = "disabled"
    # fargate only
    sandbox_ecs_cluster: str | None = None
    sandbox_task_definition: str | None = None
    sandbox_subnets: str = ""  # comma-separated
    sandbox_security_groups: str = ""  # comma-separated
    sandbox_token_secret_arn: str | None = None  # Secrets Manager; or SANDBOX_TOKEN_SECRET locally
    sandbox_token_secret: SecretStr | None = None
    sandbox_image: str = "aieos-sandbox:local"
    sandbox_runtime: str | None = None  # e.g. "runsc" for gVisor, where installed
    sandbox_default_cpus: float = Field(default=2.0, gt=0, le=16)
    sandbox_default_memory_mb: int = Field(default=2048, ge=256, le=32768)
    sandbox_default_timeout_seconds: int = Field(default=900, ge=10, le=3600)
    sandbox_max_age_seconds: int = Field(default=6 * 3600, ge=600)


class GitHubSettings(BaseSettings):
    """GitHub App credentials, read only by the tool-gateway worker. The private key is a file path
    (mounted secret), never an inline value, so it cannot leak through environment dumps."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore", frozen=True)

    github_app_id: str | None = None
    github_app_private_key_path: Path | None = None
    # AWS: read the key from Secrets Manager at startup instead of a file (never via an env var).
    github_app_private_key_secret_arn: str | None = None
    github_api_url: str = "https://api.github.com"

    @property
    def configured(self) -> bool:
        key = self.github_app_private_key_path or self.github_app_private_key_secret_arn
        return bool(self.github_app_id and key)

    def private_key_pem(self) -> str:
        if self.github_app_private_key_secret_arn:
            import boto3

            client = boto3.client("secretsmanager")
            value = client.get_secret_value(SecretId=self.github_app_private_key_secret_arn)
            return str(value["SecretString"])
        assert self.github_app_private_key_path is not None
        return self.github_app_private_key_path.read_text(encoding="utf-8")


def sandbox_token_secret(settings: SandboxSettings) -> bytes:
    """The gateway's key for per-sandbox executor tokens (Fargate backend)."""
    if settings.sandbox_token_secret_arn:
        import boto3

        value = boto3.client("secretsmanager").get_secret_value(SecretId=settings.sandbox_token_secret_arn)
        return str(value["SecretString"]).encode()
    if settings.sandbox_token_secret is not None:
        return settings.sandbox_token_secret.get_secret_value().encode()
    raise ValueError("SANDBOX_TOKEN_SECRET_ARN (or SANDBOX_TOKEN_SECRET) is required for the fargate backend")
