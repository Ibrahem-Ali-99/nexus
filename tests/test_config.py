from pathlib import Path

import pytest
from pydantic import ValidationError

from nexus.config import Environment, Settings


def test_defaults_are_safe() -> None:
    settings = Settings()
    assert settings.env is Environment.DEVELOPMENT
    assert settings.dev_bootstrap is False
    assert settings.database_url is None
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
        settings.log_level = "ERROR"  # type: ignore[misc]
