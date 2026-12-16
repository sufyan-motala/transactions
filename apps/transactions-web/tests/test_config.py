from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest

from transactions_web.config import ConfigError, Settings

KEY = "k" * 32
ENV_NAMES = (
    "SECRET_KEY",
    "DEMO_MODE",
    "DATABASE_URL",
    "XDG_DATA_HOME",
    "TZ",
    "SYNC_INTERVAL_MINUTES",
    "SYNC_COOLDOWN_MINUTES",
    "SECURE_COOKIES",
    "TRUSTED_PROXIES",
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("SECRET_KEY", KEY)


def test_defaults(tmp_path):
    settings = Settings.from_env()

    assert settings.secret_key == KEY
    assert settings.database_url == f"sqlite:///{tmp_path / 'transactions-web' / 'transactions.db'}"
    assert settings.timezone == ZoneInfo("UTC")
    assert settings.sync_interval == timedelta(minutes=360)
    assert settings.sync_cooldown == timedelta(minutes=15)
    assert settings.secure_cookies is False
    assert settings.trusted_proxies == ()
    assert settings.demo_mode is False


def test_reads_every_setting(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://example/db")
    monkeypatch.setenv("TZ", "America/Toronto")
    monkeypatch.setenv("SYNC_INTERVAL_MINUTES", "30")
    monkeypatch.setenv("SYNC_COOLDOWN_MINUTES", "5")
    monkeypatch.setenv("SECURE_COOKIES", "YES")

    settings = Settings.from_env()

    assert settings.database_url == "postgresql://example/db"
    assert settings.timezone == ZoneInfo("America/Toronto")
    assert settings.sync_interval == timedelta(minutes=30)
    assert settings.sync_cooldown == timedelta(minutes=5)
    assert settings.secure_cookies is True


@pytest.mark.parametrize("value", ["0", "-5"])
def test_non_positive_sync_interval_disables_background_sync(monkeypatch, value):
    monkeypatch.setenv("SYNC_INTERVAL_MINUTES", value)

    assert Settings.from_env().sync_interval is None


@pytest.mark.parametrize("value", ["", "short", "x" * 31])
def test_secret_key_must_be_long_enough(monkeypatch, value):
    monkeypatch.setenv("SECRET_KEY", value)

    with pytest.raises(ConfigError, match="SECRET_KEY"):
        Settings.from_env()


def test_secret_key_of_minimum_length_is_accepted(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "x" * 32)

    assert Settings.from_env().secret_key == "x" * 32


@pytest.mark.parametrize("name", ["SYNC_INTERVAL_MINUTES", "SYNC_COOLDOWN_MINUTES"])
@pytest.mark.parametrize("value", ["abc", "1.5", "5m"])
def test_integer_settings_reject_garbage(monkeypatch, name, value):
    monkeypatch.setenv(name, value)

    with pytest.raises(ConfigError, match=name):
        Settings.from_env()


@pytest.mark.parametrize("name", ["SECURE_COOKIES", "DEMO_MODE"])
def test_boolean_settings(monkeypatch, name):
    for value in ("1", "true", "True", "yes"):
        monkeypatch.setenv(name, value)
        assert getattr(Settings.from_env(), "secure_cookies" if name == "SECURE_COOKIES" else "demo_mode") is True
    for value in ("0", "false", "No"):
        monkeypatch.setenv(name, value)
        assert getattr(Settings.from_env(), "secure_cookies" if name == "SECURE_COOKIES" else "demo_mode") is False

    monkeypatch.setenv(name, "maybe")
    with pytest.raises(ConfigError, match=name):
        Settings.from_env()


@pytest.mark.parametrize("value", ["Not/AZone", "../etc/passwd"])
def test_timezone_must_be_valid(monkeypatch, value):
    monkeypatch.setenv("TZ", value)

    with pytest.raises(ConfigError, match="TZ"):
        Settings.from_env()


def test_empty_values_fall_back_to_defaults(monkeypatch):
    monkeypatch.setenv("TZ", "")
    monkeypatch.setenv("SYNC_INTERVAL_MINUTES", "")
    monkeypatch.setenv("SECURE_COOKIES", "")
    monkeypatch.setenv("DATABASE_URL", "")

    settings = Settings.from_env()

    assert settings.timezone == ZoneInfo("UTC")
    assert settings.sync_interval == timedelta(minutes=360)
    assert settings.secure_cookies is False
    assert settings.database_url.startswith("sqlite:///")


def test_trusted_proxies(monkeypatch):
    monkeypatch.setenv("TRUSTED_PROXIES", "192.0.2.0/24")
    assert [str(p) for p in Settings.from_env().trusted_proxies] == ["192.0.2.0/24"]

    monkeypatch.setenv("TRUSTED_PROXIES", "garbage")
    with pytest.raises(ConfigError, match="TRUSTED_PROXIES"):
        Settings.from_env()


def test_demo_mode_makes_a_random_secret_key_when_none_is_set(monkeypatch):
    monkeypatch.setenv("DEMO_MODE", "true")
    monkeypatch.delenv("SECRET_KEY")

    assert len(Settings.from_env().secret_key) >= 32
