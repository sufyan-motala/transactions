from ..errors import UnknownProviderError
from .base import Provider
from .demo import DemoProvider
from .simplefin import SimpleFinProvider

PROVIDERS: dict[str, type[Provider]] = {provider.name: provider for provider in (SimpleFinProvider, DemoProvider)}


def get_provider_class(name: str) -> type[Provider]:
    try:
        return PROVIDERS[name]
    except KeyError:
        raise UnknownProviderError(f"Unknown provider: {name}") from None
