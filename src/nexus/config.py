"""Typed, environment-driven settings.

Secrets are never given defaults; they must come from the environment or a secret store.
Values are read once at process start and treated as immutable.
"""

from __future__ import annotations

import hashlib
import json
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Literal, get_args

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


class Environment(StrEnum):
    DEVELOPMENT = "development"
    TEST = "test"
    PRODUCTION = "production"


class Settings(BaseSettings):
    """Process configuration. Environment variables use the ``NEXUS_`` prefix."""

    model_config = SettingsConfigDict(
        env_prefix="NEXUS_",
        env_file=None,  # .env loading is opt-in via the dev tooling, never implicit in production
        extra="forbid",
        frozen=True,
    )

    env: Environment = Environment.DEVELOPMENT
    data_dir: Path = Field(default=Path("data"), description="Root for raw/processed datasets")
    results_dir: Path = Field(default=Path("benchmarks/results"))
    log_level: str = "INFO"
    # Request-serving connection (non-owner role nexus_app, through the pooler).
    database_url: SecretStr | None = None
    # Schema-owner connection, used only by the migration CLI, never by the gateway.
    owner_database_url: SecretStr | None = None
    # Control-plane connection (role nexus_admin, direct to Postgres), used only by the admin
    # API. Without it the admin API refuses every request with 503 (ADR-023).
    admin_database_url: SecretStr | None = None
    redis_url: SecretStr | None = None
    dev_bootstrap: bool = Field(
        default=False,
        description="Enables the single-use admin bootstrap token (AC-5). Refused in production.",
    )

    # Gateway (M1) ------------------------------------------------------------------------
    gateway_host: str = "127.0.0.1"
    gateway_port: int = Field(default=8080, ge=1, le=65535)
    admin_host: str = "127.0.0.1"  # admin API on a separate port, private by default (AC-5)
    admin_port: int = Field(default=8081, ge=1, le=65535)
    admin_token: SecretStr | None = Field(
        default=None, description="Static operator token for the admin API (AC-5, P0)."
    )
    key_peppers: SecretStr | None = Field(
        default=None,
        description='JSON object {"<pepper_id>": "<base64 secret, >= 32 bytes>"} (AC-1).',
    )
    key_pepper_current: int = Field(default=1, ge=1)
    max_request_bytes: int = Field(default=1_048_576, ge=1024)
    auth_cache_ttl_seconds: float = Field(default=10.0, ge=0.0, le=60.0)
    registry_cache_ttl_seconds: float = Field(default=30.0, ge=0.0, le=60.0)
    usage_spill_dir: Path = Path("data/spill")
    usage_flush_interval_seconds: float = Field(default=0.2, gt=0.0)
    usage_batch_size: int = Field(default=500, ge=1)
    otlp_endpoint: str | None = None
    drain_grace_seconds: float = Field(default=30.0, ge=0.0)
    sse_heartbeat_seconds: float = Field(default=10.0, gt=0.0)
    upstream_connect_timeout_seconds: float = Field(default=5.0, gt=0.0)
    upstream_read_timeout_seconds: float = Field(default=300.0, gt=0.0)
    # Per egress client; bounds concurrent upstream connections (NF-3 needs >= 500 streams).
    upstream_max_connections: int = Field(default=1000, ge=1)
    # Untrusted upstream responses are bounded (SECURITY section 3.2).
    upstream_max_response_bytes: int = Field(default=8 * 1024 * 1024, ge=1024)
    upstream_max_event_bytes: int = Field(default=1024 * 1024, ge=1024)
    upstream_max_stream_bytes: int = Field(default=64 * 1024 * 1024, ge=1024)
    # Partition maintenance and usage retention (13 months is a TARGET default, U-18).
    partition_months_ahead: int = Field(default=12, ge=1, le=60)
    usage_retention_months: int = Field(default=13, ge=1)
    reservation_retention_days: int = Field(default=90, ge=35)
    # How long a rotated key keeps working so clients can switch (ADR-023); 0 = immediately.
    # Poll interval of the Postgres invalidation backstop (migration 0007): the longest a
    # replica serves cached policy after a change whose pub/sub event was lost.
    control_epoch_poll_seconds: float = Field(default=2.0, gt=0, le=60)
    # The evaluation gate on route activation (ADR-025): "enforce" requires a registered,
    # passing run bound to the exact version; "off" is an explicit, audited operator choice.
    # CA-1 exact response cache: off unless a 32-byte base64 secret is set. The TTL bound is
    # below the shortest allowed usage retention (7 days), so entries never outlive it.
    cache_key: SecretStr | None = Field(
        default=None, description="Base64 secret (>= 32 bytes) for cache HMAC and encryption."
    )
    cache_max_ttl_seconds: int = Field(default=3600, ge=1, le=86400)
    route_activation_gate: Literal["enforce", "off"] = "enforce"
    route_gate_max_age_days: int = Field(default=30, ge=1, le=365)
    tenant_purge_grace_days: int = Field(default=30, ge=1, le=3650)
    audit_retention_days: int = Field(default=400, ge=365)
    key_rotation_grace_seconds: int = Field(default=3600, ge=0, le=7 * 86400)
    # M4 reliability and budgets (RL-1..RL-6, AC-2, AC-3). Timeouts: time to the upstream's
    # response head (streams) and total request time; the output cap is injected upstream when
    # the client sets none, and bounds the reserved worst case.
    upstream_ttft_timeout_seconds: float = Field(default=60.0, gt=0.0)
    upstream_total_timeout_seconds: float = Field(default=600.0, gt=0.0)
    default_output_cap_tokens: int = Field(default=4096, ge=1)
    retry_attempts_per_deployment: int = Field(default=2, ge=1, le=5)
    retry_max_attempts: int = Field(default=4, ge=1, le=10)
    breaker_open_seconds: float = Field(default=10.0, gt=0.0)
    # Local rate limits while Redis is down are the configured ones divided by this (RL-6).
    replica_count: int = Field(default=1, ge=1)
    budget_sweep_interval_seconds: float = Field(default=30.0, gt=0.0)
    # A reservation lease outlives the longest request it can cover.
    budget_lease_margin_seconds: float = Field(default=120.0, ge=0.0)

    @field_validator("log_level")
    @classmethod
    def _valid_log_level(cls, value: str) -> str:
        allowed = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        upper = value.upper()
        if upper not in allowed:
            msg = f"log_level must be one of {sorted(allowed)}, got {value!r}"
            raise ValueError(msg)
        return upper

    def model_post_init(self, _context: object, /) -> None:
        if self.env is Environment.PRODUCTION and self.dev_bootstrap:
            msg = "NEXUS_DEV_BOOTSTRAP must not be enabled when NEXUS_ENV=production"
            raise ValueError(msg)
        if self.dev_bootstrap and self.admin_host not in LOOPBACK_HOSTS:
            msg = "NEXUS_DEV_BOOTSTRAP requires a loopback NEXUS_ADMIN_HOST"
            raise ValueError(msg)
        if self.admin_token is not None and len(self.admin_token.get_secret_value()) < 32:
            msg = "NEXUS_ADMIN_TOKEN must be at least 32 characters"
            raise ValueError(msg)
        if self.admin_token is not None and "CHANGE_ME" in self.admin_token.get_secret_value():
            msg = "NEXUS_ADMIN_TOKEN still holds the .env.example placeholder; generate a token"
            raise ValueError(msg)


def describe(settings: Settings) -> dict[str, object]:
    """The effective configuration for operators (ADR-023): secrets appear only as
    ``"configured"`` or null, never their value or a hash of it. ``fingerprint`` hashes the
    non-secret values so replicas can be compared for drift."""
    values: dict[str, object] = {}
    public: dict[str, object] = {}
    for name, field in sorted(Settings.model_fields.items()):
        value = getattr(settings, name)
        annotation = field.annotation
        if annotation is SecretStr or SecretStr in get_args(annotation):
            values[name] = None if value is None else "configured"
            continue  # set or not, secrets never move the fingerprint
        shown = value if value is None or isinstance(value, bool | int | float) else str(value)
        values[name] = public[name] = shown
    digest = hashlib.sha256(json.dumps(public, sort_keys=True).encode()).hexdigest()
    return {"settings": values, "fingerprint": digest}


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide settings, parsed once."""
    return Settings()
