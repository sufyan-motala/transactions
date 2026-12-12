"""SimpleFIN client, implementing https://www.simplefin.org/protocol.html."""

import base64
import binascii
from datetime import UTC, datetime, timedelta

import httpx

from ...errors import (
    AuthenticationError,
    InvalidSetupTokenError,
    ProviderError,
    ProviderUnavailableError,
)
from ...models import Account, Connection, FetchIssue, FetchResult, Transaction
from ...network import ensure_public_url
from ..base import Credentials, Provider
from .parsing import parse_account_set

PROTOCOL_VERSION = "2"
MAX_REQUEST_RANGE = timedelta(days=90)
"""Longest span SimpleFIN Bridge serves per request; it caps longer ones. Longer fetches are split."""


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
            response = await client.post(claim_url)
        except httpx.HTTPError as e:
            raise ProviderUnavailableError("Could not reach the SimpleFIN server to claim the token.") from e

        if response.status_code == 403:
            raise InvalidSetupTokenError(
                "This setup token was already claimed or does not exist. If you did not "
                "claim it yourself, disable it with your SimpleFIN provider immediately."
            )
        if response.is_error:
            raise ProviderUnavailableError(f"SimpleFIN returned HTTP {response.status_code} while claiming the token.")

        access_url = response.text.strip()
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

        results = [
            await self._fetch_window(base_url, auth, window_start, window_end)
            for window_start, window_end in _request_windows(start, end)
        ]
        return _merge(results)

    async def _fetch_window(self, base_url: str, auth: httpx.BasicAuth, start: datetime, end: datetime) -> FetchResult:
        params = {
            "start-date": _epoch(start),
            "end-date": _epoch(end),
            "pending": "1",
            "version": PROTOCOL_VERSION,
        }
        try:
            response = await self.client.get(f"{base_url}/accounts", params=params, auth=auth)
        except httpx.HTTPError as e:
            raise ProviderUnavailableError("Could not reach the SimpleFIN server.") from e

        if response.status_code == 403:
            raise AuthenticationError(
                "SimpleFIN rejected the stored credentials; access may have been revoked. "
                "Reconnect with a new setup token."
            )
        if response.status_code == 402:
            raise ProviderError("SimpleFIN requires payment. Check your subscription with your SimpleFIN provider.")
        if response.is_error:
            raise ProviderUnavailableError(f"SimpleFIN returned HTTP {response.status_code}.")

        try:
            payload = response.json()
        except ValueError as e:
            raise ProviderUnavailableError("SimpleFIN returned a response that is not valid JSON.") from e
        return parse_account_set(payload)


def _decode_setup_token(setup_token: str) -> str:
    """A setup token is a Base64-encoded claim URL."""
    try:
        claim_url = base64.b64decode(setup_token.strip(), validate=True).decode()
        is_https = httpx.URL(claim_url).scheme == "https"
    except (binascii.Error, UnicodeDecodeError, httpx.InvalidURL) as e:
        raise InvalidSetupTokenError(
            "The setup token is not valid. Copy the full token from your SimpleFIN provider."
        ) from e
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
