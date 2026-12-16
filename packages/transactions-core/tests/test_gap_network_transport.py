"""The provider transport must fail closed if it cannot pin connections to public addresses."""

import httpcore
import httpx
import pytest

from transactions_core import network
from transactions_core.network import PublicOnlyBackend, create_provider_transport


class _TransportWithoutPool(httpx.AsyncHTTPTransport):
    """Mimics an httpx release that stores its connection pool elsewhere."""

    def __init__(self) -> None:
        super().__init__()
        del self._pool


class _PoolWithoutBackend(httpx.AsyncHTTPTransport):
    """Mimics an httpcore release that renamed the pool's network backend attribute."""

    def __init__(self) -> None:
        super().__init__()
        del self._pool._network_backend  # pyright: ignore[reportAttributeAccessIssue]


@pytest.mark.parametrize("transport_class", [_TransportWithoutPool, _PoolWithoutBackend], ids=["no-pool", "no-backend"])
def test_refuses_to_build_a_transport_it_cannot_pin(monkeypatch, transport_class):
    monkeypatch.setattr(network.httpx, "AsyncHTTPTransport", transport_class)
    with pytest.raises(RuntimeError, match="public-only network backend"):
        create_provider_transport()


@pytest.mark.anyio
async def test_sleep_is_delegated_to_the_inner_backend():
    slept: list[float] = []

    class Inner(httpcore.AsyncNetworkBackend):
        async def sleep(self, seconds: float) -> None:
            slept.append(seconds)

    await PublicOnlyBackend(Inner()).sleep(0.25)
    assert slept == [0.25]
