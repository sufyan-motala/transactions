"""Pins ``Encryptor.generate_key`` as callable on an instance, which mutation testing showed was untested."""

from transactions_core.security import Encryptor


def test_generate_key_works_from_an_instance():
    encryptor = Encryptor(Encryptor.generate_key())

    other = Encryptor(encryptor.generate_key())

    assert other.decrypt(other.encrypt("secret")) == "secret"
