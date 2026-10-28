import httpx

from transactions_core import Provider, get_provider_class

from . import config


def get_provider(client: httpx.AsyncClient) -> Provider:
    """
    Reads config and returns the correct initialized Provider.
    Raises ValueError if config is missing, UnknownProviderError if it names an unknown provider.
    """
    conf = config.get_config()
    provider_name = conf.get("provider")

    if not provider_name:
        raise ValueError("No provider configured. Run 'finance setup' first.")

    return get_provider_class(provider_name)(conf.get("payload", {}), client)
