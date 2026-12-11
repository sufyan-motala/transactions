import pytest

from transactions_core.security import DecryptionError, Encryptor


def test_round_trips():
    encryptor = Encryptor.from_secret("a" * 64)

    ciphertext = encryptor.encrypt("https://user:pw@bridge.example")

    assert "user:pw@" not in ciphertext
    assert encryptor.decrypt(ciphertext) == "https://user:pw@bridge.example"


def test_same_secret_derives_same_key():
    ciphertext = Encryptor.from_secret("secret").encrypt("data")

    assert Encryptor.from_secret("secret").decrypt(ciphertext) == "data"


def test_wrong_key_raises():
    ciphertext = Encryptor.from_secret("secret").encrypt("data")

    with pytest.raises(DecryptionError):
        Encryptor.from_secret("other").decrypt(ciphertext)


def test_corrupt_ciphertext_raises():
    with pytest.raises(DecryptionError):
        Encryptor(Encryptor.generate_key()).decrypt("not-a-token")
