from datetime import timedelta

import pytest

from transactions_web.config import ConfigError, Settings, database_url_from_env

KEY = "k" * 32
ENV_VARS = [
    "SECRET_KEY",
    "DEMO_MODE",
    "SYNC_INTERVAL_MINUTES",
    "SYNC_COOLDOWN_MINUTES",
    "SECURE_COOKIES",
    "TRUSTED_PROXIES",
    "TZ",
    "DATABASE_URL",
    "XDG_DATA_HOME",
]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def test_defaults(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", KEY)
    settings = Settings.from_env()

    assert str(settings.timezone) == "UTC"
    assert settings.sync_interval == timedelta(hours=6)
    assert settings.sync_cooldown == timedelta(minutes=15)
    assert settings.secure_cookies is False
    assert settings.trusted_proxies == ()
    assert settings.demo_mode is False


@pytest.mark.parametrize("key", ["", "short", "k" * 31])
def test_short_or_missing_secret_key_is_rejected(monkeypatch, key):
    monkeypatch.setenv("SECRET_KEY", key)
    with pytest.raises(ConfigError, match="SECRET_KEY"):
        Settings.from_env()


def test_secret_key_of_minimum_length_is_accepted(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "k" * 32)
    assert Settings.from_env().secret_key == "k" * 32


def test_demo_mode_without_key_generates_a_usable_one(monkeypatch, caplog):
    monkeypatch.setenv("DEMO_MODE", "yes")
    first, second = Settings.from_env(), Settings.from_env()

    assert first.demo_mode
    assert len(first.secret_key) >= 32
    assert first.secret_key != second.secret_key
    assert "random key" in caplog.text


def test_demo_mode_keeps_an_explicit_key(monkeypatch):
    monkeypatch.setenv("DEMO_MODE", "1")
    monkeypatch.setenv("SECRET_KEY", KEY)
    assert Settings.from_env().secret_key == KEY


def test_short_explicit_key_is_still_rejected_in_demo_mode(monkeypatch):
    monkeypatch.setenv("DEMO_MODE", "1")
    monkeypatch.setenv("SECRET_KEY", "short")
    with pytest.raises(ConfigError):
        Settings.from_env()


@pytest.mark.parametrize(
    ("value", "expected"),
    [("1", True), ("TRUE", True), ("Yes", True), ("0", False), ("No", False), ("false", False), ("", False)],
)
def test_boolean_parsing(monkeypatch, value, expected):
    monkeypatch.setenv("SECRET_KEY", KEY)
    monkeypatch.setenv("SECURE_COOKIES", value)
    assert Settings.from_env().secure_cookies is expected


def test_invalid_boolean_is_rejected(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", KEY)
    monkeypatch.setenv("SECURE_COOKIES", "maybe")
    with pytest.raises(ConfigError, match="SECURE_COOKIES.*'maybe'"):
        Settings.from_env()


def test_invalid_integer_is_rejected(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", KEY)
    monkeypatch.setenv("SYNC_COOLDOWN_MINUTES", "1.5")
    with pytest.raises(ConfigError, match="SYNC_COOLDOWN_MINUTES"):
        Settings.from_env()


@pytest.mark.parametrize("value", ["0", "-5"])
def test_non_positive_sync_interval_disables_background_sync(monkeypatch, value):
    monkeypatch.setenv("SECRET_KEY", KEY)
    monkeypatch.setenv("SYNC_INTERVAL_MINUTES", value)
    assert Settings.from_env().sync_interval is None


def test_custom_intervals(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", KEY)
    monkeypatch.setenv("SYNC_INTERVAL_MINUTES", "30")
    monkeypatch.setenv("SYNC_COOLDOWN_MINUTES", "0")
    settings = Settings.from_env()
    assert settings.sync_interval == timedelta(minutes=30)
    assert settings.sync_cooldown == timedelta(0)


@pytest.mark.parametrize("value", ["Not/AZone", "../etc/passwd", "UTC\\x00"])
def test_invalid_timezone_is_rejected(monkeypatch, value):
    monkeypatch.setenv("SECRET_KEY", KEY)
    monkeypatch.setenv("TZ", value)
    with pytest.raises(ConfigError, match="TZ"):
        Settings.from_env()


def test_valid_timezone(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", KEY)
    monkeypatch.setenv("TZ", "America/Toronto")
    assert str(Settings.from_env().timezone) == "America/Toronto"


def test_trusted_proxies_parsed_and_invalid_rejected(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", KEY)
    monkeypatch.setenv("TRUSTED_PROXIES", "10.0.0.1, 192.0.2.0/24")
    assert [str(n) for n in Settings.from_env().trusted_proxies] == ["10.0.0.1/32", "192.0.2.0/24"]

    monkeypatch.setenv("TRUSTED_PROXIES", "not-an-ip")
    with pytest.raises(ConfigError, match="TRUSTED_PROXIES"):
        Settings.from_env()


def test_database_url_precedence(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    assert database_url_from_env() == f"sqlite:///{tmp_path}/transactions-web/transactions.db"

    monkeypatch.setenv("DATABASE_URL", "sqlite:///custom.db")
    assert database_url_from_env() == "sqlite:///custom.db"


def test_database_url_falls_back_to_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert database_url_from_env() == f"sqlite:///{tmp_path}/.local/share/transactions-web/transactions.db"
