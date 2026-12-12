"""Exceptions raised by providers.

Messages are written for end users and must never contain credentials, so apps
can display them directly.
"""


class ProviderError(Exception):
    """A provider request failed."""


class InvalidSetupTokenError(ProviderError):
    """The setup token is malformed, already used, or unknown to the provider."""


class AuthenticationError(ProviderError):
    """Stored credentials were rejected or revoked; the user must reconnect."""


class ProviderUnavailableError(ProviderError):
    """The provider could not be reached or returned an unusable response. Retrying may help."""


class BlockedAddressError(ProviderError):
    """A provider URL points somewhere the server must not request, such as a private network."""


class UnknownProviderError(ProviderError):
    """No provider is registered under the requested name."""
