"""Application settings, read from environment variables."""

import logging
import os
import secrets
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .network import IPNetwork, parse_trusted_proxies

APP_NAME = "transactions-web"
MIN_SECRET_KEY_LENGTH = 32
PLACEHOLDER_SECRET_KEYS = frozenset({"replace_with_at_least_32_random_characters"})
"""Example values from the README. They are public and long enough, so they must be refused."""

logger = logging.getLogger(__name__)


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Settings:
    secret_key: str
    """Signs sessions and encrypts provider credentials. Changing it invalidates both."""
    database_url: str
    timezone: ZoneInfo
    """Used to display dates and group transactions by month."""
    sync_interval: timedelta | None
    """How often links are synced in the background; ``None`` disables background sync."""
    sync_cooldown: timedelta
    """Minimum time between syncs of a link, protecting provider rate limits."""
    secure_cookies: bool
    """Only send the session cookie over HTTPS. Enable when served behind TLS."""
    trusted_proxies: tuple[IPNetwork, ...] = ()
    """Reverse proxies whose ``X-Forwarded-For`` header is believed. Empty: none."""
    demo_mode: bool = False
    """Public demo: each visitor gets a sandbox with sample data, without signing in. See ``demo.py``."""

    @classmethod
    def from_env(cls) -> "Settings":
        demo_mode = _bool_env("DEMO_MODE", False)
        secret_key = os.environ.get("SECRET_KEY", "")
        if demo_mode and not secret_key:
            # Nothing worth protecting is encrypted in a demo, so a throwaway key will do.
            secret_key = secrets.token_hex(32)
            logger.warning(
                "DEMO_MODE is on and SECRET_KEY is not set, so a random key is used. "
                "Every visitor's demo session resets when the app restarts."
            )
        if len(secret_key) < MIN_SECRET_KEY_LENGTH or secret_key in PLACEHOLDER_SECRET_KEYS:
            raise ConfigError(
                f"SECRET_KEY must be set to at least {MIN_SECRET_KEY_LENGTH} random characters, "
                "e.g. the output of `openssl rand -hex 32`."
            )

        sync_interval_minutes = _int_env("SYNC_INTERVAL_MINUTES", 360)
        return cls(
            secret_key=secret_key,
            database_url=database_url_from_env(),
            timezone=_timezone_env("TZ", "UTC"),
            sync_interval=timedelta(minutes=sync_interval_minutes) if sync_interval_minutes > 0 else None,
            sync_cooldown=timedelta(minutes=_int_env("SYNC_COOLDOWN_MINUTES", 15)),
            secure_cookies=_bool_env("SECURE_COOKIES", False),
            trusted_proxies=_trusted_proxies_env("TRUSTED_PROXIES"),
            demo_mode=demo_mode,
        )


def database_url_from_env() -> str:
    """``DATABASE_URL``, or a SQLite file in the user data directory (``$XDG_DATA_HOME``)."""
    if url := os.environ.get("DATABASE_URL"):
        return url
    data_home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return f"sqlite:///{data_home / APP_NAME / 'transactions.db'}"


def _int_env(name: str, default: int) -> int:
    value = os.environ.get(name)
    if not value:
        return default
    try:
        return int(value)
    except ValueError:
        raise ConfigError(f"{name} must be a whole number, got {value!r}") from None


def _bool_env(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if not value:
        return default
    if value.lower() in ("1", "true", "yes"):
        return True
    if value.lower() in ("0", "false", "no"):
        return False
    raise ConfigError(f"{name} must be true or false, got {value!r}")


def _trusted_proxies_env(name: str) -> tuple[IPNetwork, ...]:
    value = os.environ.get(name, "")
    try:
        return parse_trusted_proxies(value)
    except ValueError:
        raise ConfigError(
            f"{name} must be comma-separated IP addresses or CIDR ranges such as 192.0.2.0/24, got {value!r}"
        ) from None


def _timezone_env(name: str, default: str) -> ZoneInfo:
    value = os.environ.get(name) or default
    try:
        return ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise ConfigError(f"{name} must be an IANA time zone such as America/Toronto, got {value!r}") from None
