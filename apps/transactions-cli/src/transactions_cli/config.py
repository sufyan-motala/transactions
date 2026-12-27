"""The configured provider and its credentials, stored encrypted on disk.

The encryption key lives in the system keyring, or comes from
``TRANSACTIONS_CLI_KEY`` on machines without one (servers, cron jobs).
"""

import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

import keyring
from keyring.errors import KeyringError

from transactions_core import Credentials
from transactions_core.security import DecryptionError, Encryptor

APP_NAME = "transactions-cli"
KEY_ENV = "TRANSACTIONS_CLI_KEY"
MIN_KEY_LENGTH = 32
KEYRING_SERVICE = APP_NAME
KEYRING_USERNAME = "master-key"


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class ProviderConfig:
    provider: str
    credentials: Credentials


def config_file() -> Path:
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return config_home / APP_NAME / "config.json"


def load() -> ProviderConfig:
    path = config_file()
    try:
        data = json.loads(path.read_text())
        provider, encrypted_credentials = data["provider"], data["credentials"]
    except FileNotFoundError as e:
        raise ConfigError("No provider configured. Run `finance setup` first.") from e
    except OSError as e:
        raise ConfigError(f"Can't read {path} ({e.strerror}). Check its owner and permissions.") from e
    except (ValueError, KeyError, TypeError) as e:
        raise ConfigError(f"{path} is corrupt. Run `finance setup` again.") from e

    try:
        credentials = json.loads(_encryptor(create=False).decrypt(encrypted_credentials))
    except DecryptionError as e:
        raise ConfigError("Stored credentials could not be decrypted. Run `finance setup` again.") from e
    return ProviderConfig(provider=provider, credentials=credentials)


def save(config: ProviderConfig) -> None:
    encrypted_credentials = _encryptor(create=True).encrypt(json.dumps(dict(config.credentials)))

    path = config_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Create the file readable by the owner only, before any secrets are written to it.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as file:
            os.fchmod(fd, 0o600)  # In case the file already existed with wider permissions.
            json.dump({"provider": config.provider, "credentials": encrypted_credentials}, file, indent=2)
    except OSError as e:
        raise _cannot_write(path, e) from e


def ensure_can_save() -> None:
    """Raise ``ConfigError`` if ``save`` would fail, leaving any existing configuration as it is.

    Creates the key in the keyring and the configuration directory if needed.
    """
    _encryptor(create=True)

    path = config_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(path, os.O_WRONLY)
        except FileNotFoundError:
            # Try the directory instead: an empty config file left behind would look corrupt.
            with tempfile.TemporaryFile(dir=path.parent):
                return
        try:
            os.fchmod(fd, 0o600)  # Only the owner may do this, and ``save`` will.
        finally:
            os.close(fd)
    except OSError as e:
        raise _cannot_write(path, e) from e


def _cannot_write(path: Path, error: OSError) -> ConfigError:
    return ConfigError(f"Can't write {path} ({error.strerror}). Check its owner and permissions.")


def _encryptor(create: bool) -> Encryptor:
    """Use the key from the environment, else the keyring, generating one there if ``create``."""
    if secret := os.environ.get(KEY_ENV):
        if len(secret) < MIN_KEY_LENGTH:
            raise ConfigError(f"{KEY_ENV} must be at least {MIN_KEY_LENGTH} random characters.")
        return Encryptor.from_secret(secret)

    try:
        key = keyring.get_password(KEYRING_SERVICE, KEYRING_USERNAME)
        if key is None:
            if not create:
                raise ConfigError("The encryption key is missing from the system keyring. Run `finance setup` again.")
            key = Encryptor.generate_key().decode()
            keyring.set_password(KEYRING_SERVICE, KEYRING_USERNAME, key)
    except KeyringError as e:
        raise ConfigError(
            f"No usable system keyring ({e}). Set {KEY_ENV} to a random secret instead, "
            f"e.g. `export {KEY_ENV}=$(openssl rand -hex 32)`."
        ) from e
    return Encryptor(key.encode())
