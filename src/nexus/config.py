"""Typed, environment-driven settings.

Secrets are never given defaults; they must come from the environment or a secret store.
Values are read once at process start and treated as immutable.
"""

from __future__ import annotations

from enum import StrEnum
from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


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
    # Present so that misconfiguration is caught at startup; unused until M1.
    database_url: SecretStr | None = None
    redis_url: SecretStr | None = None
    dev_bootstrap: bool = Field(
        default=False,
        description="Enables the single-use admin bootstrap token (AC-5). Refused in production.",
    )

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


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide settings, parsed once."""
    return Settings()
