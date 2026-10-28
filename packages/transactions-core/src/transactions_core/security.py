import base64

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF


class DecryptionError(Exception):
    """The ciphertext is corrupt or was encrypted with a different key."""


class Encryptor:
    """Symmetric encryption for secrets at rest, such as provider credentials."""

    def __init__(self, key: bytes):
        """``key`` is a URL-safe Base64-encoded 32-byte Fernet key."""
        self._fernet = Fernet(key)

    @classmethod
    def from_secret(cls, secret: str) -> "Encryptor":
        """Derive a key from a high-entropy application secret.

        Uses HKDF rather than a password KDF, so ``secret`` must be random
        (e.g. ``openssl rand -hex 32``), not a human-chosen password.
        """
        hkdf = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"transactions/encryptor")
        return cls(base64.urlsafe_b64encode(hkdf.derive(secret.encode())))

    @staticmethod
    def generate_key() -> bytes:
        return Fernet.generate_key()

    def encrypt(self, plaintext: str) -> str:
        return self._fernet.encrypt(plaintext.encode()).decode()

    def decrypt(self, ciphertext: str) -> str:
        try:
            return self._fernet.decrypt(ciphertext.encode()).decode()
        except InvalidToken as e:
            raise DecryptionError("Could not decrypt data; the encryption key may have changed.") from e
