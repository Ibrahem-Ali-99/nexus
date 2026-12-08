import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from nexus.config import Environment, Settings


def test_defaults_are_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in [n for n in os.environ if n.startswith("NEXUS_")]:
        monkeypatch.delenv(name)  # defaults only, whatever the test process inherited
    settings = Settings()
    assert settings.env is Environment.DEVELOPMENT
    assert settings.dev_bootstrap is False
    assert settings.database_url is None
    assert settings.admin_token is None
    assert settings.gateway_host == "127.0.0.1"
    assert settings.admin_host == "127.0.0.1"
    assert settings.data_dir == Path("data")


def test_reads_prefixed_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEXUS_ENV", "test")
    monkeypatch.setenv("NEXUS_LOG_LEVEL", "debug")
    settings = Settings()
    assert settings.env is Environment.TEST
    assert settings.log_level == "DEBUG"


def test_rejects_unknown_log_level(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEXUS_LOG_LEVEL", "verbose")
    with pytest.raises(ValidationError, match="log_level"):
        Settings()


def test_secrets_are_not_rendered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEXUS_DATABASE_URL", "postgresql://u:supersecret@h/db")
    settings = Settings()
    assert "supersecret" not in repr(settings)
    assert settings.database_url is not None
    assert "supersecret" in settings.database_url.get_secret_value()


def test_dev_bootstrap_refused_in_production(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEXUS_ENV", "production")
    monkeypatch.setenv("NEXUS_DEV_BOOTSTRAP", "true")
    with pytest.raises(ValidationError, match="DEV_BOOTSTRAP"):
        Settings()


def test_settings_are_immutable() -> None:
    settings = Settings()
    with pytest.raises(ValidationError):
        settings.log_level = "ERROR"


def test_dev_bootstrap_requires_loopback_admin_bind(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEXUS_DEV_BOOTSTRAP", "true")
    monkeypatch.setenv("NEXUS_ADMIN_HOST", "0.0.0.0")  # noqa: S104 (asserting it is refused)
    with pytest.raises(ValidationError, match="loopback"):
        Settings()


def test_short_admin_token_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEXUS_ADMIN_TOKEN", "short")
    with pytest.raises(ValidationError, match="32 characters"):
        Settings()


def test_placeholder_admin_token_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEXUS_ADMIN_TOKEN", "CHANGE_ME_AT_LEAST_32_CHARACTERS_LONG")
    with pytest.raises(ValidationError, match="placeholder"):
        Settings()
