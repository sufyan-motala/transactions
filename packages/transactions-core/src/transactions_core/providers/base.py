from abc import ABC, abstractmethod
from collections.abc import Mapping
from datetime import datetime
from typing import ClassVar

import httpx

from ..models import FetchResult

type Credentials = Mapping[str, str]
"""Long-lived provider secrets. Callers must encrypt these at rest."""


class Provider(ABC):
    """An aggregator that exposes accounts and transactions for a set of credentials.

    The caller owns the ``httpx.AsyncClient`` and its lifecycle, so a single
    client can be shared across providers.
    """

    name: ClassVar[str]
    """Stable identifier, persisted alongside credentials. Never change it."""
    display_name: ClassVar[str]
    description: ClassVar[str]
    """One sentence telling users what connecting through this provider involves."""
    sample_data: ClassVar[bool] = False
    """Whether the provider generates sample data instead of connecting to a real one.

    Sample-data providers never use the network. Apps can use this to offer
    them only where real connections are unwanted, such as a public demo.
    """

    def __init__(self, credentials: Credentials, client: httpx.AsyncClient):
        self.credentials = credentials
        self.client = client

    @classmethod
    @abstractmethod
    async def connect(cls, setup_token: str, client: httpx.AsyncClient) -> Credentials:
        """Exchange a one-time setup token for long-lived credentials."""

    @abstractmethod
    async def fetch(self, start: datetime, end: datetime | None = None) -> FetchResult:
        """Fetch all accounts with transactions in ``[start, end)``.

        ``end`` defaults to now. Raises a ``ProviderError`` subclass when nothing
        usable could be fetched; partial failures are reported as
        ``FetchResult.issues``.
        """
