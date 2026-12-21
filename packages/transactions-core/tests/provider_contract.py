"""The contract every provider must meet, run against each provider in the registry.

``test_provider_contract.py`` runs ``ProviderContract`` for every class in
``PROVIDERS``. Each provider supplies a ``ProviderAdapter``: a setup token, a
fetch window and, unless it is a sample-data provider, recorded responses that
``respx`` serves in place of the network. A registered provider without an
adapter fails every check, saying what to add.

The checks are provider-neutral: they look only at the ``Provider`` interface
and the models in ``transactions_core.models``, never at a wire format.
"""

import dataclasses
import json
import re
from collections.abc import AsyncIterator, Callable, Iterator, Mapping, Sequence, Set
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from inspect import isabstract
from typing import Any, ClassVar

import httpx
import pytest
import respx

from transactions_core import (
    PROVIDERS,
    Account,
    AuthenticationError,
    FetchResult,
    InvalidSetupTokenError,
    Provider,
    Transaction,
)

type Routes = Callable[[respx.Router], None]
"""Installs recorded responses on a router; requests matching none of them fail the check."""

NAME_PATTERN = re.compile(r"[a-z][a-z0-9_-]*")
"""Provider names appear in URLs (``/connect/<name>``) and are persisted, so they stay simple."""


@dataclass(frozen=True)
class ProviderAdapter:
    """What the contract needs to exercise one provider without the real network."""

    provider: type[Provider]
    setup_token: str
    """A token ``connect`` accepts, given ``routes``."""
    start: datetime
    end: datetime
    """The fetch window. The data in it must include pending and posted transactions."""
    routes: Routes | None
    """Recorded responses for connecting and fetching. ``None`` for sample-data providers."""
    invalid_setup_tokens: Sequence[str]
    """Tokens ``connect`` must refuse with ``InvalidSetupTokenError``, without any network request.
    Empty only for a provider that accepts every token, such as a sample-data one."""
    rejected_credentials: Mapping[str, str]
    """Credentials ``fetch`` must refuse with ``AuthenticationError``, given ``rejected_routes``."""
    rejected_routes: Routes | None = None
    partial_failure: Routes | None = None
    """Responses with a partial failure, which ``fetch`` must report as issues alongside the data.
    ``None`` if the provider has no partial failures."""
    lone_surrogates: Routes | None = None
    """Responses whose text, in as many fields as possible (names, descriptions, payee, memo, extra keys
    and values, error messages and identifiers), holds lone UTF-16 surrogates such as ``\\ud83d``.
    Required unless the provider is sample_data."""
    secrets: Sequence[str] = ()
    """Fragments of tokens and credentials that must never appear in errors, issues or request URLs."""
    account_extra: Mapping[tuple[str, str], Mapping[str, Any]] = field(default_factory=dict)
    """``(connection_id, account_id)``: provider-specific fields the account's ``extra`` must keep."""
    transaction_extra: Mapping[tuple[str, str, str], Mapping[str, Any]] = field(default_factory=dict)
    """``(connection_id, account_id, transaction_id)``: fields the transaction's ``extra`` must keep."""


class RefusingTransport(httpx.AsyncBaseTransport):
    """Fails every request, counting them; the only client sample-data providers are given."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        raise httpx.ConnectError("Sample-data providers must not use the network", request=request)


@dataclass
class Network:
    client: httpx.AsyncClient
    requests: list[httpx.Request]
    """Every request the provider made, answered or not."""
    unexpected: list[httpx.Request]
    """Requests no recorded response matched."""


@asynccontextmanager
async def recorded(adapter: ProviderAdapter, routes: Routes | None) -> AsyncIterator[Network]:
    """A client serving only ``routes``; sample-data providers get one that refuses everything.

    ``respx`` stays active either way, with a catch-all route last, so a request
    through any other client is caught and counted too. The request lists are
    filled in when the block exits.
    """
    transport = RefusingTransport()
    with respx.mock(assert_all_called=False) as router:
        if routes is not None and not adapter.provider.sample_data:
            routes(router)
        unexpected = router.route(name="unexpected").mock(
            side_effect=httpx.ConnectError("No recorded response for this request")
        )
        client = httpx.AsyncClient(transport=transport) if adapter.provider.sample_data else httpx.AsyncClient()
        result = Network(client=client, requests=[], unexpected=[])
        try:
            async with client:
                yield result
        finally:
            result.requests[:] = [*transport.requests, *(call.request for call in router.calls)]
            result.unexpected[:] = [call.request for call in unexpected.calls]


def error_texts(error: BaseException) -> Iterator[str]:
    """``str`` and ``repr`` of an exception and everything it was raised from, as logs would show them."""
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield str(current)
        yield repr(current)
        current = current.__cause__ or current.__context__


def assert_no_leak(texts: Iterator[str] | Sequence[str], secrets: Sequence[str]) -> None:
    for text in texts:
        for secret in secrets:
            if secret:
                assert secret not in text, f"A secret leaked into {text!r}"


def assert_utc(moment: datetime | None, what: str) -> None:
    if moment is None:
        return
    assert isinstance(moment, datetime), f"{what} is {type(moment).__name__}, not datetime"
    assert moment.utcoffset() == timedelta(0), f"{what} is {moment!r}, not timezone-aware UTC"


def assert_money(amount: Decimal | None, what: str) -> None:
    if amount is None:
        return
    assert isinstance(amount, Decimal), f"{what} is {type(amount).__name__}, not Decimal"
    assert amount.is_finite(), f"{what} is {amount!r}"


def assert_extra(extra: Mapping[str, Any], what: str) -> None:
    assert isinstance(extra, Mapping), f"{what}.extra is not a mapping"
    assert all(isinstance(key, str) for key in extra), f"{what}.extra has non-string keys"
    # Apps store `extra` as JSON.
    json.dumps(dict(extra))


def strings(value: Any, path: str = "result") -> Iterator[tuple[str, str]]:
    """``(path, text)`` for every ``str`` reachable from ``value``.

    Walks dataclasses, pydantic-style models (``model_fields``), mappings (keys included),
    and lists, tuples and sets, so a string nested anywhere in a result is found.
    """
    if isinstance(value, str):
        yield path, value
    elif dataclasses.is_dataclass(value) and not isinstance(value, type):
        for item in dataclasses.fields(value):
            yield from strings(getattr(value, item.name), f"{path}.{item.name}")
    elif not isinstance(value, type) and isinstance(getattr(type(value), "model_fields", None), Mapping):
        for name in type(value).model_fields:
            yield from strings(getattr(value, name), f"{path}.{name}")
    elif isinstance(value, Mapping):
        for key, item in value.items():
            yield from strings(key, f"{path} key {key!r}")
            yield from strings(item, f"{path}[{key!r}]")
    elif isinstance(value, list | tuple | Set):
        for index, item in enumerate(value):
            yield from strings(item, f"{path}[{index}]")


def assert_utf8_text(result: FetchResult) -> None:
    """Every string in ``result`` is valid text: apps store it in SQLite, which needs UTF-8.

    A lone UTF-16 surrogate (e.g. from a JSON escape like ``\\ud83d``, half an emoji) is a
    ``str`` Python accepts but UTF-8 cannot encode; one of them failed the whole sync.
    """
    bad = []
    for path, text in strings(result):
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:
            bad.append(f"{path} = {text!r}")
    assert not bad, f"Strings that are not valid UTF-8 text: {bad}"


def account_key(account: Account) -> tuple[str, str]:
    return account.connection_id, account.id


def transaction_key(transaction: Transaction) -> tuple[str, str, str]:
    return transaction.connection_id, transaction.account_id, transaction.id


def record_keys(result: FetchResult) -> tuple[set[str], set[tuple[str, str]], set[tuple[str, str, str]]]:
    return (
        {connection.id for connection in result.connections},
        {account_key(account) for account in result.accounts},
        {transaction_key(transaction) for transaction in result.transactions},
    )


def assert_unique(keys: list[Any], what: str) -> None:
    duplicates = sorted({key for key in keys if keys.count(key) > 1}, key=str)
    assert not duplicates, f"Duplicate {what}: {duplicates}"


def assert_consistent(result: FetchResult, adapter: ProviderAdapter) -> None:
    """Records reference each other correctly and use the neutral types."""
    assert isinstance(result, FetchResult)
    for records in (result.connections, result.accounts, result.transactions, result.issues):
        assert isinstance(records, list)

    assert_unique([connection.id for connection in result.connections], "connection ids")
    assert_unique([account_key(account) for account in result.accounts], "account ids within a connection")
    assert_unique(
        [transaction_key(transaction) for transaction in result.transactions], "transaction ids within an account"
    )

    connection_ids = {connection.id for connection in result.connections}
    for connection in result.connections:
        assert isinstance(connection.id, str) and connection.id, f"Connection has an empty id: {connection!r}"
        assert isinstance(connection.name, str)

    accounts = {account_key(account) for account in result.accounts}
    for account in result.accounts:
        what = f"Account {account_key(account)}"
        assert isinstance(account.id, str) and account.id, f"{what} has an empty id"
        assert account.connection_id in connection_ids, f"{what} names a connection that wasn't returned"
        assert isinstance(account.name, str)
        assert isinstance(account.currency, str) and account.currency, f"{what} has no currency"
        assert_money(account.balance, f"{what}.balance")
        assert account.balance is not None, f"{what} has no balance"
        assert_money(account.available_balance, f"{what}.available_balance")
        assert account.balance_date is not None, f"{what} has no balance_date"
        assert_utc(account.balance_date, f"{what}.balance_date")
        assert_extra(account.extra, what)

    for transaction in result.transactions:
        what = f"Transaction {transaction_key(transaction)}"
        assert isinstance(transaction.id, str) and transaction.id, f"{what} has an empty id"
        assert (transaction.connection_id, transaction.account_id) in accounts, (
            f"{what} names an account that wasn't returned in its connection"
        )
        assert_money(transaction.amount, f"{what}.amount")
        assert transaction.amount is not None, f"{what} has no amount"
        assert isinstance(transaction.description, str)
        assert_utc(transaction.posted_at, f"{what}.posted_at")
        assert_utc(transaction.transacted_at, f"{what}.transacted_at")
        assert isinstance(transaction.pending, bool), f"{what}.pending is not a bool"
        assert transaction.pending or transaction.posted_at is not None, f"{what} is neither pending nor posted"
        assert_extra(transaction.extra, what)

    for issue in result.issues:
        assert isinstance(issue.code, str) and issue.code, f"Issue has no code: {issue!r}"
        assert isinstance(issue.message, str) and issue.message, f"Issue has no message: {issue!r}"
    assert_no_leak([issue.message for issue in result.issues], adapter.secrets)
    assert_utf8_text(result)


class ProviderContract:
    """Checks one provider against the ``Provider`` contract; parametrized over the registry.

    Subclass it as ``Test…`` and set ``adapters`` to one ``ProviderAdapter`` per provider.
    """

    adapters: ClassVar[Sequence[ProviderAdapter]] = ()
    pytestmark = pytest.mark.anyio

    @pytest.fixture(params=sorted(PROVIDERS))
    def adapter(self, request: pytest.FixtureRequest) -> ProviderAdapter:
        name: str = request.param
        adapters = {adapter.provider.name: adapter for adapter in self.adapters}
        if name not in adapters:
            pytest.fail(
                f"Provider {name!r} ({PROVIDERS[name].__name__}) has no conformance adapter. Add a "
                f"ProviderAdapter for it to ADAPTERS in packages/transactions-core/tests/test_provider_contract.py "
                f"(see provider_contract.py for the fields), with recorded responses unless it is sample_data.",
                pytrace=False,
            )
        return adapters[name]

    async def fetch(self, adapter: ProviderAdapter, routes: Routes | None = None) -> tuple[FetchResult, Network]:
        """Connect with the adapter's token, then fetch its window."""
        routes = routes or adapter.routes
        async with recorded(adapter, routes) as net:
            credentials = await adapter.provider.connect(adapter.setup_token, net.client)
            result = await adapter.provider(credentials, net.client).fetch(adapter.start, adapter.end)
        assert not net.unexpected, f"Requests without a recorded response: {[str(r.url) for r in net.unexpected]}"
        return result, net

    # Class attributes

    def test_is_registered_under_its_name(self, adapter: ProviderAdapter):
        provider = adapter.provider
        assert PROVIDERS[provider.name] is provider
        # An inherited name would let a subclass silently replace its parent in the registry.
        assert "name" in vars(provider), f"{provider.__name__} must set its own `name`"
        assert NAME_PATTERN.fullmatch(provider.name), f"Provider name {provider.name!r} is not a lowercase slug"
        assert not isabstract(provider), f"{provider.__name__} leaves abstract methods unimplemented"

    def test_describes_itself(self, adapter: ProviderAdapter):
        provider = adapter.provider
        assert isinstance(provider.display_name, str) and provider.display_name.strip()
        assert isinstance(provider.description, str) and provider.description.strip()
        assert provider.description.rstrip().endswith("."), "The description is one sentence, ending with a period"
        assert isinstance(provider.sample_data, bool)

    # connect()

    async def test_connect_returns_credentials(self, adapter: ProviderAdapter):
        async with recorded(adapter, adapter.routes) as net:
            credentials = await adapter.provider.connect(adapter.setup_token, net.client)

        assert isinstance(credentials, Mapping) and credentials, "connect() must return non-empty credentials"
        assert all(isinstance(key, str) and isinstance(value, str) for key, value in credentials.items()), (
            "Credentials map strings to strings, so they can be encrypted and stored"
        )
        assert not net.unexpected

    async def test_connect_refuses_invalid_tokens_without_leaking_them(self, adapter: ProviderAdapter):
        if not adapter.invalid_setup_tokens:
            pytest.skip(f"{adapter.provider.display_name} accepts every setup token")
        for token in adapter.invalid_setup_tokens:
            async with recorded(adapter, adapter.routes) as net:
                with pytest.raises(InvalidSetupTokenError) as exc_info:
                    await adapter.provider.connect(token, net.client)
            assert not net.requests, "An invalid token must be refused before any request"
            assert_no_leak(error_texts(exc_info.value), [token.strip(), *adapter.secrets])

    # fetch()

    async def test_fetch_returns_consistent_records(self, adapter: ProviderAdapter):
        result, _ = await self.fetch(adapter)

        assert_consistent(result, adapter)
        # Without these the checks above prove little; extend the adapter's data instead of weakening them.
        assert result.connections and result.accounts and result.transactions, "The adapter's data is empty"
        assert any(t.pending for t in result.transactions), "The adapter's data has no pending transactions"
        assert any(not t.pending for t in result.transactions), "The adapter's data has no posted transactions"

    async def test_fetch_respects_the_window(self, adapter: ProviderAdapter):
        result, _ = await self.fetch(adapter)

        for transaction in result.transactions:
            dates = [moment for moment in (transaction.posted_at, transaction.transacted_at) if moment is not None]
            if not dates:
                continue  # Pending with no date yet.
            assert any(adapter.start <= moment < adapter.end for moment in dates), (
                f"Transaction {transaction_key(transaction)} is outside [{adapter.start}, {adapter.end})"
            )

    async def test_fetch_ids_are_stable(self, adapter: ProviderAdapter):
        # Sync matches stored records by these ids; ids that change duplicate every transaction.
        first, _ = await self.fetch(adapter)
        second, _ = await self.fetch(adapter)

        assert record_keys(first) == record_keys(second)

    async def test_fetch_keeps_provider_specific_fields_in_extra(self, adapter: ProviderAdapter):
        assert adapter.account_extra or adapter.transaction_extra, (
            "The adapter must name at least one record whose provider-specific fields belong in `extra`"
        )
        result, _ = await self.fetch(adapter)

        accounts = {account_key(account): account for account in result.accounts}
        for key, expected in adapter.account_extra.items():
            assert key in accounts, f"Account {key} was not returned"
            assert dict(accounts[key].extra).items() >= dict(expected).items()
        transactions = {transaction_key(transaction): transaction for transaction in result.transactions}
        for key, expected in adapter.transaction_extra.items():
            assert key in transactions, f"Transaction {key} was not returned"
            assert dict(transactions[key].extra).items() >= dict(expected).items()

    async def test_fetch_reports_partial_failures_as_issues(self, adapter: ProviderAdapter):
        if adapter.partial_failure is None:
            pytest.skip(f"{adapter.provider.display_name} has no partial failures")
        result, _ = await self.fetch(adapter, adapter.partial_failure)

        assert result.issues, "A partial failure must be reported in FetchResult.issues"
        assert result.accounts, "Data fetched despite a partial failure must still be returned"
        assert_consistent(result, adapter)

    async def test_fetch_returns_only_utf8_text(self, adapter: ProviderAdapter):
        # Sample-data providers are checked on their sample path; the others on their recorded responses.
        result, _ = await self.fetch(adapter)

        assert any(True for _ in strings(result)), "The result has no text to check"
        assert_utf8_text(result)

    async def test_fetch_replaces_or_skips_lone_surrogates(self, adapter: ProviderAdapter):
        if adapter.provider.sample_data:
            pytest.skip(f"{adapter.provider.display_name} generates its own data")
        assert adapter.lone_surrogates is not None, (
            "The adapter must have `lone_surrogates`: recorded responses whose text holds lone UTF-16 "
            "surrogates, which fetch() must replace or skip so they never reach the database"
        )
        result, _ = await self.fetch(adapter, adapter.lone_surrogates)

        assert result.accounts and result.transactions, "Data with lone surrogates in its text must still be returned"
        assert_consistent(result, adapter)
        assert_utf8_text(result)

    async def test_fetch_refuses_rejected_credentials_without_leaking_them(self, adapter: ProviderAdapter):
        async with recorded(adapter, adapter.rejected_routes) as net:
            provider = adapter.provider(adapter.rejected_credentials, net.client)
            with pytest.raises(AuthenticationError) as exc_info:
                await provider.fetch(adapter.start, adapter.end)

        assert_no_leak(error_texts(exc_info.value), [*adapter.rejected_credentials.values(), *adapter.secrets])

    # Network use

    async def test_uses_the_network_only_if_not_sample_data(self, adapter: ProviderAdapter):
        _, net = await self.fetch(adapter)

        if adapter.provider.sample_data:
            assert not net.requests, f"A sample_data provider made requests: {[str(r.url) for r in net.requests]}"
        else:
            assert net.requests, "A provider that makes no requests generates its data: set sample_data = True"
        assert_no_leak([str(request.url) for request in net.requests], adapter.secrets)
