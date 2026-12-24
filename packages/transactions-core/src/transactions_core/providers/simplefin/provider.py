"""SimpleFIN client, implementing https://www.simplefin.org/protocol.html."""

import asyncio
import base64
import binascii
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import httpx

from ...errors import (
    AuthenticationError,
    InvalidSetupTokenError,
    ProviderError,
    ProviderUnavailableError,
)
from ...models import PARTIAL_FETCH_CODE, Account, Connection, FetchIssue, FetchResult, Transaction
from ...network import IDENTITY_ENCODING, ensure_public_url, read_limited
from ..base import Credentials, Provider
from .parsing import parse_account_set

PROTOCOL_VERSION = "2"
MAX_REQUEST_RANGE = timedelta(days=90)
"""Longest span SimpleFIN Bridge serves per request; it caps longer ones. Longer fetches are split."""
RETRY_DELAYS = (2.0, 10.0)
"""Seconds to wait before each retry of a request that failed transiently, so at most ``len + 1`` attempts."""
MAX_RETRY_AFTER = 30.0
"""Longest ``Retry-After`` honoured; a server asking for more is not retried, so a sync never stalls on it."""
MAX_CLAIM_BYTES = 64 * 1024
"""Largest claim response read. It holds a single access URL; httpx refuses longer URLs anyway."""
MAX_ACCOUNTS_BYTES = 16 * 1024 * 1024
"""Largest Account Set read per request window: over 40,000 transactions at 400 bytes each. The server is whoever
the setup token names, so without a cap an endless response would exhaust the app's memory."""
MAX_ACCOUNTS_VALUES = 500_000
"""Most JSON values in an Account Set: over 30,000 transactions with 15 fields each. The size cap alone is not
enough, since a 3-byte value can take hundreds of bytes once parsed. The costliest shape measured within
both limits took about 400 MB."""

_parser = ThreadPoolExecutor(max_workers=1, thread_name_prefix="simplefin-parser")
"""Parses Account Sets off the event loop. One thread for all links, so only one parse at a time needs the memory
for its decoded JSON; bodies waiting their turn and finished results still add up."""

_sleep = asyncio.sleep
"""Indirection so tests can run retries without waiting."""


class SimpleFinProvider(Provider):
    """Credentials hold a single ``access_url`` with HTTP Basic Auth embedded in it.

    The credentials are split out of the URL before every request so they never
    appear in URLs that end up in exceptions or logs.
    """

    name = "simplefin"
    display_name = "SimpleFIN"
    description = "Connect banks through a SimpleFIN server, such as SimpleFIN Bridge, using a setup token."

    @classmethod
    async def connect(cls, setup_token: str, client: httpx.AsyncClient) -> Credentials:
        claim_url = _decode_setup_token(setup_token)
        await ensure_public_url(claim_url)
        try:
            async with client.stream("POST", claim_url, headers=IDENTITY_ENCODING) as response:
                body = b"" if response.is_error else await read_limited(response, MAX_CLAIM_BYTES)
        except httpx.HTTPError as e:
            raise ProviderUnavailableError("Could not reach the SimpleFIN server to claim the token.") from e

        if response.status_code == 403:
            raise InvalidSetupTokenError(
                "This setup token was already claimed or does not exist. If you did not "
                "claim it yourself, disable it with your SimpleFIN provider immediately."
            )
        if response.is_error:
            raise ProviderUnavailableError(f"SimpleFIN returned HTTP {response.status_code} while claiming the token.")

        access_url = body.decode(errors="replace").strip()
        try:
            base_url, _ = _split_access_url(access_url)
        except ValueError as e:
            raise ProviderUnavailableError("SimpleFIN returned an invalid access URL.") from e
        await ensure_public_url(base_url)
        return {"access_url": access_url}

    async def fetch(self, start: datetime, end: datetime | None = None) -> FetchResult:
        end = end or datetime.now(UTC)
        if start.tzinfo is None or end.tzinfo is None:
            raise ValueError("Datetimes passed to providers must be timezone-aware")
        try:
            base_url, auth = _split_access_url(self.credentials["access_url"])
        except (KeyError, ValueError) as e:
            raise AuthenticationError(
                "Stored SimpleFIN credentials are invalid. Reconnect with a new setup token."
            ) from e
        # Checked on every sync too: the host's DNS may have changed since connecting.
        await ensure_public_url(base_url)

        results: list[FetchResult] = []
        issues: list[FetchIssue] = []
        for window_start, window_end in _request_windows(start, end):
            try:
                results.append(await self._fetch_window(base_url, auth, window_start, window_end))
            except ProviderUnavailableError as e:
                if not results:
                    raise
                # Windows run newest first, so what is already fetched is the most valuable part. Keep it, and
                # report the gap; an issue naming no account also stops stored pending transactions being pruned.
                issues.append(FetchIssue(code=PARTIAL_FETCH_CODE, message=f"Older transactions were not fetched: {e}"))
                break
        merged = _merge(results)
        return FetchResult(
            connections=merged.connections,
            accounts=merged.accounts,
            transactions=merged.transactions,
            issues=[*merged.issues, *issues],
        )

    async def _fetch_window(self, base_url: str, auth: httpx.BasicAuth, start: datetime, end: datetime) -> FetchResult:
        """Request one window, retrying transient failures a bounded number of times.

        Authentication, payment and rate-limit responses are never retried: repeating them can't succeed, and
        rate-limited retries would only extend the limit.
        """
        for attempt in range(len(RETRY_DELAYS) + 1):
            try:
                return await self._request_window(base_url, auth, start, end)
            except _Transient as e:
                if attempt == len(RETRY_DELAYS) or (e.retry_after or 0) > MAX_RETRY_AFTER:
                    raise e.error from None
                await _sleep(max(RETRY_DELAYS[attempt], e.retry_after or 0))
        raise AssertionError("unreachable")  # pragma: no cover

    async def _request_window(
        self, base_url: str, auth: httpx.BasicAuth, start: datetime, end: datetime
    ) -> FetchResult:
        params = {
            "start-date": _epoch(start),
            "end-date": _epoch(end),
            "pending": "1",
            "version": PROTOCOL_VERSION,
        }
        try:
            async with self.client.stream(
                "GET", f"{base_url}/accounts", params=params, auth=auth, headers=IDENTITY_ENCODING
            ) as response:
                body = b"" if response.is_error else await read_limited(response, MAX_ACCOUNTS_BYTES)
        except httpx.TimeoutException as e:
            raise _Transient(ProviderUnavailableError("The SimpleFIN server took too long to respond.")) from e
        except httpx.HTTPError as e:
            raise _Transient(ProviderUnavailableError("Could not reach the SimpleFIN server.")) from e

        if response.status_code == 403:
            raise AuthenticationError(
                "SimpleFIN rejected the stored credentials; access may have been revoked. "
                "Reconnect with a new setup token."
            )
        if response.status_code == 402:
            raise ProviderError("SimpleFIN requires payment. Check your subscription with your SimpleFIN provider.")
        if response.status_code == 429:
            raise ProviderUnavailableError("SimpleFIN is limiting requests. It will be retried at the next sync.")
        if response.status_code >= 500:
            raise _Transient(
                ProviderUnavailableError(f"SimpleFIN returned HTTP {response.status_code}."),
                retry_after=_retry_after(response),
            )
        if response.is_error:
            raise ProviderUnavailableError(f"SimpleFIN returned HTTP {response.status_code}.")

        return await asyncio.get_running_loop().run_in_executor(_parser, _parse_body, body)


class _Transient(Exception):
    """A failure worth retrying; ``error`` is what to raise if the retries run out."""

    def __init__(self, error: ProviderUnavailableError, retry_after: float | None = None):
        super().__init__(str(error))
        self.error = error
        self.retry_after = retry_after


def _parse_body(body: bytes) -> FetchResult:
    # Every value but the first follows one of these. Those inside strings count too, which the limit allows for.
    if sum(body.count(mark) for mark in (b",", b"[", b"{")) > MAX_ACCOUNTS_VALUES:
        raise ProviderUnavailableError("SimpleFIN returned a response with too many values.")
    try:
        payload = json.loads(body)
    except ValueError as e:
        raise ProviderUnavailableError("SimpleFIN returned a response that is not valid JSON.") from e
    except RecursionError as e:
        raise ProviderUnavailableError("SimpleFIN returned a response that is nested too deeply.") from e
    return parse_account_set(payload)


def _retry_after(response: httpx.Response) -> float | None:
    """The ``Retry-After`` header in seconds, if it is a plain number (HTTP dates are ignored)."""
    try:
        return max(0.0, float(response.headers["Retry-After"]))
    except (KeyError, ValueError):
        return None


_INVALID_TOKEN = "The setup token is not valid. Copy the full token from your SimpleFIN provider."


def _decode_setup_token(setup_token: str) -> str:
    """A setup token is a Base64-encoded claim URL."""
    # str.strip() also drops Unicode whitespace (a trailing NBSP from a rich-text paste), as before.
    setup_token = setup_token.strip()
    # Checked before decoding, deliberately not in an `except ValueError`: b64decode raises a bare
    # ValueError for non-ASCII text (a smart quote pasted from a chat app) and chains an error whose
    # repr contains the token.
    if not setup_token or not setup_token.isascii():
        raise InvalidSetupTokenError(_INVALID_TOKEN)
    try:
        claim_url = base64.b64decode(setup_token, validate=True).decode()
        is_https = httpx.URL(claim_url).scheme == "https"
    except (binascii.Error, UnicodeDecodeError, httpx.InvalidURL) as e:
        raise InvalidSetupTokenError(_INVALID_TOKEN) from e
    if not is_https:
        raise InvalidSetupTokenError("The setup token does not point to a secure (HTTPS) server.")
    return claim_url


def _split_access_url(access_url: str) -> tuple[str, httpx.BasicAuth]:
    """Separate an access URL into its base URL and Basic Auth credentials.

    Error messages deliberately omit the URL, since it contains the credentials.
    """
    try:
        url = httpx.URL(access_url)
    except httpx.InvalidURL as e:
        raise ValueError("Access URL is not a valid URL") from e
    if url.scheme != "https":
        raise ValueError("Access URL must use HTTPS")
    if not url.username or not url.password:
        raise ValueError("Access URL must contain credentials")

    base_url = str(url.copy_with(username=None, password=None)).rstrip("/")
    return base_url, httpx.BasicAuth(url.username, url.password)


def _request_windows(start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    """Split ``[start, end)`` into windows no longer than ``MAX_REQUEST_RANGE``, newest first.

    Always returns at least one window, so an empty range still fetches balances.
    """
    windows = []
    while True:
        window_start = max(start, end - MAX_REQUEST_RANGE)
        windows.append((window_start, end))
        if window_start <= start:
            return windows
        end = window_start


def _merge(results: list[FetchResult]) -> FetchResult:
    """Combine results fetched newest window first; the newest copy of each record wins."""
    connections: dict[str, Connection] = {}
    accounts: dict[tuple[str, str], Account] = {}
    transactions: dict[tuple[str, str, str], Transaction] = {}
    issues: dict[FetchIssue, None] = {}
    for result in results:
        for connection in result.connections:
            connections.setdefault(connection.id, connection)
        for account in result.accounts:
            accounts.setdefault((account.connection_id, account.id), account)
        for transaction in result.transactions:
            transactions.setdefault((transaction.connection_id, transaction.account_id, transaction.id), transaction)
        issues.update(dict.fromkeys(result.issues))
    return FetchResult(
        connections=list(connections.values()),
        accounts=list(accounts.values()),
        transactions=list(transactions.values()),
        issues=list(issues),
    )


def _epoch(moment: datetime) -> str:
    return str(int(moment.timestamp()))
