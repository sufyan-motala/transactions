"""Provider-neutral financial data models.

Every provider translates its own wire format into these types, so apps never
depend on a specific aggregator. Datetimes are always timezone-aware (UTC) and
monetary values are always ``Decimal``.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

PARTIAL_FETCH_CODE = "client.incomplete_history"
"""Issue code for older history that could not be fetched while newer history was."""

INVALID_DATA_CODE = "client.invalid_data"
"""Issue code for a record, or a list of them, skipped because it was malformed."""

INVALID_HISTORY_CODE = "client.invalid_history"
"""Issue code for an account whose whole transaction list could not be read, so everything in it is missing."""


@dataclass(frozen=True)
class Connection:
    """A single login at a financial institution, through which accounts are reached.

    One set of provider credentials may expose several connections, e.g. a
    SimpleFIN access URL linked to two banks.
    """

    id: str
    name: str
    institution_id: str | None = None
    institution_url: str | None = None


@dataclass(frozen=True)
class Account:
    id: str
    """Unique within its connection, not globally."""
    connection_id: str
    name: str
    currency: str
    """An ISO 4217 code, or a provider-specific identifier for custom currencies."""
    balance: Decimal
    balance_date: datetime
    """When ``balance`` and ``available_balance`` took effect."""
    available_balance: Decimal | None = None
    extra: Mapping[str, Any] = field(default_factory=dict)
    """Provider-specific data with no neutral equivalent."""


@dataclass(frozen=True)
class Transaction:
    id: str
    """Unique within its account, not globally."""
    connection_id: str
    account_id: str
    amount: Decimal
    """Positive for money into the account, negative for money out."""
    description: str
    posted_at: datetime | None
    """``None`` while the transaction is pending and has not posted."""
    transacted_at: datetime | None = None
    pending: bool = False
    payee: str | None = None
    memo: str | None = None
    extra: Mapping[str, Any] = field(default_factory=dict)
    """Provider-specific data with no neutral equivalent."""

    @property
    def occurred_at(self) -> datetime | None:
        """Best known time of the transaction, preferring when it happened over when it posted."""
        return self.transacted_at or self.posted_at


@dataclass(frozen=True)
class FetchIssue:
    """A problem the provider reported alongside otherwise usable data.

    For example, one bank in a multi-bank connection failing to refresh.
    """

    code: str
    """Provider-defined machine-readable code. Codes starting ``client.`` are reserved for the ones above and apps' own,
    so providers must not pass them on from a server."""
    message: str
    """Human-readable description. Untrusted: escape before displaying."""
    connection_id: str | None = None
    account_id: str | None = None


@dataclass(frozen=True)
class FetchResult:
    connections: list[Connection]
    accounts: list[Account]
    transactions: list[Transaction]
    issues: list[FetchIssue]
