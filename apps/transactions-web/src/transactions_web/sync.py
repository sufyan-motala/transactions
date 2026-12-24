"""Pulls data from providers into the database.

Each sync fetches a window of recent history and upserts it, so history older
than the window is kept. Pending transactions that a provider stops returning
are deleted, since they have either posted under a new id or been dropped.
"""

import asyncio
import json
import logging
import re
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta

import httpx
from sqlalchemy import Engine, delete, func, or_, select
from sqlalchemy.orm import Session

from transactions_core import INVALID_DATA_CODE, PARTIAL_FETCH_CODE, FetchResult, ProviderError, get_provider_class
from transactions_core import models as core
from transactions_core.providers import Provider
from transactions_core.security import DecryptionError, Encryptor

from .db import utcnow
from .models import Account, Connection, Link, Transaction

logger = logging.getLogger(__name__)

INITIAL_HISTORY = timedelta(days=90)
OVERLAP = timedelta(days=14)
"""How far before the last successful sync to re-fetch, to pick up late-posting and amended transactions."""
MAX_CATCH_UP = INITIAL_HISTORY * 3
"""Furthest back a sync reaches while an older window keeps failing, so each retry adds bounded requests."""
BACKGROUND_CHECK_PERIOD = timedelta(minutes=5)
"""How often the background task looks for links that are due a sync."""
LOOKUP_BATCH = 500
"""Transaction ids per lookup query, well under SQLite's limit on bound parameters."""
NEW_ACCOUNT_DELAYED_CODE = "client.new_account_delayed"
"""Issue code for an account left out of a sync because its older history could not be fetched."""
UNEXPECTED_ERROR = "An unexpected error occurred while syncing."
FETCH_TIMEOUT = timedelta(minutes=5)
"""Longest a provider may take to fetch one link, retries included, so a hung provider can't hold the link's lock."""
TIMEOUT_ERROR = "The provider took too long to respond. It will be tried again at the next sync."
MAX_ISSUE_LENGTH = 300
"""Provider-reported issues are untrusted; longer ones are cut short before being stored."""
MAX_ERROR_LENGTH = 500
"""Provider error text is untrusted too; longer ones are cut short before being stored in ``last_sync_error``."""


class SyncService:
    def __init__(self, engine: Engine, encryptor: Encryptor, client: httpx.AsyncClient, cooldown: timedelta):
        self._engine = engine
        self._encryptor = encryptor
        self._client = client
        self._cooldown = cooldown
        # Per link, with how many callers hold or await it; freed when none do, so it can't grow forever.
        self._locks: dict[int, tuple[asyncio.Lock, int]] = {}

    async def connect(self, user_id: int, provider_name: str, setup_token: str) -> None:
        """Create a link from a setup token and run its first sync.

        Raises ``ProviderError`` if the token cannot be exchanged for credentials.
        """
        provider_class = get_provider_class(provider_name)
        credentials = await provider_class.connect(setup_token, self._client)

        with Session(self._engine) as session:
            link = Link(
                user_id=user_id,
                provider=provider_name,
                encrypted_credentials=self._encryptor.encrypt(json.dumps(dict(credentials))),
            )
            session.add(link)
            session.commit()
            link_id = link.id

        await self.sync_link(link_id)

    async def sync_user(self, user_id: int) -> bool:
        """Sync each of a user's links that was not synced within the cooldown.

        Returns whether any link was synced.
        """
        with Session(self._engine) as session:
            link_ids = session.scalars(select(Link.id).where(Link.user_id == user_id)).all()
        return await self._sync_each(link_ids, min_age=self._cooldown)

    async def sync_due(self, interval: timedelta) -> None:
        """Sync every link not attempted within ``interval``, or the cooldown if it is longer."""
        interval = max(interval, self._cooldown)
        cutoff = utcnow() - interval
        with Session(self._engine) as session:
            link_ids = session.scalars(
                select(Link.id).where(or_(Link.last_sync_attempt_at.is_(None), Link.last_sync_attempt_at < cutoff))
            ).all()
        await self._sync_each(link_ids, min_age=interval)

    async def sync_link(self, link_id: int, min_age: timedelta = timedelta(0)) -> bool:
        """Fetch and store a link's data, unless it was attempted less than ``min_age`` ago.

        Returns whether a sync was attempted. Failures are recorded on the link rather than raised.
        """
        async with self._link_lock(link_id):
            with Session(self._engine) as session:
                link = session.get(Link, link_id)
                now = utcnow()
                if link is None or (link.last_sync_attempt_at and now - link.last_sync_attempt_at < min_age):
                    return False

                # Committed before fetching, so the attempt counts towards the cooldown even if storing fails.
                link.last_sync_attempt_at = now
                if link.last_synced_at:
                    start = max(link.last_synced_at - OVERLAP, now - MAX_CATCH_UP)
                    clamped = start > link.last_synced_at - OVERLAP
                    # Providers return only transactions dated inside the window, and a stored pending one the
                    # fetch didn't ask about would be deleted as vanished, so reach back to the oldest of them. Only as
                    # far as a first sync goes: older ones are stale, and a wider window costs provider requests.
                    if (oldest := _oldest_pending(session, link_id)) is not None:
                        start = min(start, max(oldest, now - INITIAL_HISTORY))
                    # A bank that needs attention can stop reporting while syncs of the link still succeed. What it
                    # posted meanwhile arrives once it is fixed, dated before the usual window, so look back further
                    # until a sync reports no such problem.
                    if link.history_incomplete:
                        start = min(start, now - INITIAL_HISTORY)
                else:
                    start, clamped = now - INITIAL_HISTORY, False
                provider_name, encrypted_credentials = link.provider, link.encrypted_credentials
                session.commit()

            result: FetchResult | None = None
            error: str | None = None
            secrets: list[str] = []
            try:
                credentials = json.loads(self._encryptor.decrypt(encrypted_credentials))
                secrets = _secrets(credentials)
                provider = get_provider_class(provider_name)(credentials, self._client)
                deadline = asyncio.get_running_loop().time() + FETCH_TIMEOUT.total_seconds()
                async with asyncio.timeout_at(deadline):
                    fetched = await provider.fetch(start, now)
                if start > now - INITIAL_HISTORY and (new := self._new_accounts(link_id, fetched)):
                    fetched = await _with_initial_history(provider, fetched, new, now, deadline)
                # Only now: storing new accounts after a failure above would lose their older history for good.
                result = fetched
            except TimeoutError:
                error = TIMEOUT_ERROR
            except ProviderError as e:
                error = redact(str(e), secrets)[:MAX_ERROR_LENGTH]
            except DecryptionError:
                error = "Stored credentials could not be decrypted; SECRET_KEY may have changed. Reconnect."
            except Exception:
                logger.exception("Unexpected error syncing link %s", link_id)
                error = UNEXPECTED_ERROR

            with Session(self._engine) as session:
                # The link may have been disconnected while fetching.
                if result is not None and (link := session.get(Link, link_id)):
                    try:
                        store_result(session, link, result, now)
                    except Exception:
                        logger.exception("Could not store sync of link %s", link_id)
                        session.rollback()
                        error = UNEXPECTED_ERROR
                    else:
                        # An older window that failed is only refetched if the next sync starts before it, so
                        # leave the watermark where it was until a sync gets the full history. Once the start is
                        # clamped, anything older is out of reach anyway, so advance rather than retry forever.
                        if clamped or not any(issue.code == PARTIAL_FETCH_CODE for issue in result.issues):
                            link.last_synced_at = now
                        link.last_sync_error = None
                        # Only problems of a bank or account. A general notice may be about the request itself, such as
                        # its date range, and a longer one could then bring the same notice back at every sync. So
                        # would a malformed record, holding back its account's pending cleanup all the while.
                        link.history_incomplete = any(
                            (issue.connection_id or issue.account_id) and issue.code != INVALID_DATA_CODE
                            for issue in result.issues
                        )
                        link.sync_issues = [
                            redact(issue.message, secrets)[:MAX_ISSUE_LENGTH] for issue in result.issues
                        ]
                        session.commit()
                if error is not None and (link := session.get(Link, link_id)):
                    link.last_sync_error = error
                    session.commit()
            return True

    def _new_accounts(self, link_id: int, result: FetchResult) -> list[core.Account]:
        """The fetched accounts not stored yet, such as those of a bank added to the link after connecting it."""
        with Session(self._engine) as session:
            stored = {
                (connection_id, account_id)
                for connection_id, account_id in session.execute(
                    select(Connection.external_id, Account.external_id)
                    .join(Account, Account.connection_id == Connection.id)
                    .where(Connection.link_id == link_id)
                )
            }
        return [account for account in result.accounts if (account.connection_id, account.id) not in stored]

    @asynccontextmanager
    async def _link_lock(self, link_id: int) -> AsyncIterator[None]:
        """Serialises syncs of one link."""
        lock, users = self._locks.get(link_id, (asyncio.Lock(), 0))
        self._locks[link_id] = (lock, users + 1)
        try:
            async with lock:
                yield
        finally:
            lock, users = self._locks[link_id]
            if users == 1:
                del self._locks[link_id]
            else:
                self._locks[link_id] = (lock, users - 1)

    async def _sync_each(self, link_ids: Sequence[int], min_age: timedelta) -> bool:
        """Sync links concurrently, so one failing (e.g. deleted mid-sync) does not stop the others.

        Returns whether any link was synced.
        """
        results = await asyncio.gather(
            *(self.sync_link(link_id, min_age=min_age) for link_id in link_ids), return_exceptions=True
        )
        for link_id, result in zip(link_ids, results, strict=True):
            if isinstance(result, BaseException):
                logger.error("Could not save sync of link %s", link_id, exc_info=result)
        return any(result is True for result in results)


async def run_background_sync(service: SyncService, interval: timedelta) -> None:
    """Periodically sync links that are due. Runs until cancelled."""
    while True:
        try:
            await service.sync_due(interval)
        except Exception:
            logger.exception("Background sync failed")
        await asyncio.sleep(BACKGROUND_CHECK_PERIOD.total_seconds())


async def _with_initial_history(
    provider: Provider, result: FetchResult, new: list[core.Account], now: datetime, deadline: float
) -> FetchResult:
    """``result`` fetched again as far back as a first sync goes, for the sake of its ``new`` accounts.

    If that fails, ``result`` without those accounts: once stored they would no longer be new, and their
    history would never be fetched. The next sync tries again.
    """
    try:
        async with asyncio.timeout_at(deadline):
            longer = await provider.fetch(now - INITIAL_HISTORY, now)
        gap = next((issue.message for issue in longer.issues if issue.code == PARTIAL_FETCH_CODE), None)
        if gap is None:
            return longer
        reason = gap
    except TimeoutError:
        reason = TIMEOUT_ERROR
    except ProviderError as e:
        reason = str(e)
    except Exception:
        # Handled here too: the caller would store the short result, new accounts included.
        logger.exception("Unexpected error fetching the history of new accounts")
        reason = UNEXPECTED_ERROR
    # One issue per account, so vanished pending transactions of the other accounts are still removed.
    issues = [
        core.FetchIssue(
            code=NEW_ACCOUNT_DELAYED_CODE,
            message=f"New accounts are added once their history can be fetched: {account.name}. {reason}",
            connection_id=account.connection_id,
            account_id=account.id,
        )
        for account in new
    ]
    return replace(
        result,
        accounts=[account for account in result.accounts if account not in new],
        issues=[*result.issues, *issues],
    )


def _secrets(credentials: object) -> list[str]:
    """Every string worth masking in the stored credentials: each value, and the parts of URLs holding secrets."""
    values = credentials.values() if isinstance(credentials, dict) else []
    secrets: set[str] = set()
    for value in values:
        if not isinstance(value, str) or not value:
            continue
        secrets.add(value)
        try:
            url = httpx.URL(value)
        except httpx.InvalidURL:
            continue
        secrets.update(part for part in (url.username, url.password) if part)
    return sorted(secrets, key=len, reverse=True)


_URL_USERINFO = re.compile(r"(?<=//)[^/\s@]+@")


def redact(message: str, secrets: Sequence[str]) -> str:
    """Mask credentials in text shown to the user.

    Provider messages are meant to be free of credentials, but they can include text from a remote server, or an
    exception that echoes a URL. Masks the stored secrets (longest first) and the user info of any URL.
    """
    for secret in secrets:
        message = message.replace(secret, "***")
    return _URL_USERINFO.sub("***@", message)


def store_result(session: Session, link: Link, result: FetchResult, now: datetime) -> None:
    connections = _upsert_connections(session, link, result.connections)
    accounts = _upsert_accounts(session, link, connections, result.accounts)
    seen = _upsert_transactions(session, accounts, result.transactions, now)

    # A reported problem may mean the transaction lists it covers are incomplete: an
    # account's, every account of a connection, or, when it names neither, every account.
    if any(not issue.connection_id and not issue.account_id for issue in result.issues):
        return
    accounts_with_issues = {issue.account_id for issue in result.issues if issue.account_id}
    connections_with_issues = {
        issue.connection_id for issue in result.issues if issue.connection_id and not issue.account_id
    }
    for (connection_id, account_id), account in accounts.items():
        if account_id not in accounts_with_issues and connection_id not in connections_with_issues:
            _delete_vanished_pending(session, account, seen[account.id])


def _upsert_connections(session: Session, link: Link, fetched: list[core.Connection]) -> dict[str, Connection]:
    """Returns every connection of the link, keyed by external id."""
    rows = {row.external_id: row for row in session.scalars(select(Connection).where(Connection.link_id == link.id))}
    for connection in fetched:
        row = rows.get(connection.id) or Connection(link_id=link.id, external_id=connection.id)
        row.name = connection.name
        row.institution_id = connection.institution_id
        row.institution_url = connection.institution_url
        session.add(row)
        rows[connection.id] = row
    session.flush()
    return rows


def _upsert_accounts(
    session: Session, link: Link, connections: dict[str, Connection], fetched: list[core.Account]
) -> dict[tuple[str, str], Account]:
    """Returns the fetched accounts, keyed by external (connection id, account id)."""
    existing = {
        (row.connection_id, row.external_id): row
        for row in session.scalars(select(Account).join(Connection).where(Connection.link_id == link.id))
    }
    rows: dict[tuple[str, str], Account] = {}
    for account in fetched:
        connection = connections.get(account.connection_id)
        if connection is None:
            # The provider referenced a connection it did not describe.
            connection = Connection(link_id=link.id, external_id=account.connection_id, name=account.connection_id)
            session.add(connection)
            session.flush()
            connections[account.connection_id] = connection

        row = existing.get((connection.id, account.id)) or Account(connection_id=connection.id, external_id=account.id)
        # A provider repeating an account updates the same row instead of inserting a duplicate.
        existing[(connection.id, account.id)] = row
        row.name = account.name
        row.currency = account.currency
        row.balance = account.balance
        row.available_balance = account.available_balance
        row.balance_date = account.balance_date
        row.extra = dict(account.extra)
        session.add(row)
        rows[(account.connection_id, account.id)] = row
    session.flush()
    return rows


def _upsert_transactions(
    session: Session,
    accounts: dict[tuple[str, str], Account],
    fetched: list[core.Transaction],
    now: datetime,
) -> dict[int, set[str]]:
    """Returns the external ids fetched, keyed by account row id."""
    account_ids = [account.id for account in accounts.values()]
    # Only the rows being refreshed are loaded, not the account's whole history.
    fetched_ids = list({transaction.id for transaction in fetched})
    existing: dict[tuple[int, str], Transaction] = {}
    for start in range(0, len(fetched_ids), LOOKUP_BATCH):
        batch = fetched_ids[start : start + LOOKUP_BATCH]
        for row in session.scalars(
            select(Transaction).where(Transaction.account_id.in_(account_ids), Transaction.external_id.in_(batch))
        ):
            existing[(row.account_id, row.external_id)] = row
    seen: dict[int, set[str]] = {account_id: set() for account_id in account_ids}

    for transaction in fetched:
        account = accounts.get((transaction.connection_id, transaction.account_id))
        if account is None:
            continue
        row = existing.get((account.id, transaction.id))
        if row is None:
            row = Transaction(account_id=account.id, external_id=transaction.id, first_seen_at=now)
            existing[(account.id, transaction.id)] = row
        row.amount = transaction.amount
        row.description = transaction.description
        row.payee = transaction.payee
        row.memo = transaction.memo
        row.pending = transaction.pending
        row.posted_at = transaction.posted_at
        row.transacted_at = transaction.transacted_at
        row.occurred_at = transaction.occurred_at or row.first_seen_at
        row.extra = dict(transaction.extra)
        session.add(row)
        seen[account.id].add(transaction.id)
    return seen


def _oldest_pending(session: Session, link_id: int) -> datetime | None:
    """The earliest date (posted or transacted) of the link's stored pending transactions."""
    dates = session.execute(
        select(func.min(Transaction.posted_at), func.min(Transaction.transacted_at))
        .join(Account, Transaction.account_id == Account.id)
        .join(Connection, Account.connection_id == Connection.id)
        .where(Connection.link_id == link_id, Transaction.pending.is_(True))
    ).one()
    return min((date for date in dates if date is not None), default=None)


def _delete_vanished_pending(session: Session, account: Account, seen_external_ids: set[str]) -> None:
    # The fetched ids can outnumber SQLite's bound-variable limit, so rather than one
    # NOT IN (...) over them, find the stored pending ids that vanished and delete in batches.
    pending_ids = session.scalars(
        select(Transaction.external_id).where(Transaction.account_id == account.id, Transaction.pending.is_(True))
    )
    vanished = [external_id for external_id in pending_ids if external_id not in seen_external_ids]
    for start in range(0, len(vanished), LOOKUP_BATCH):
        session.execute(
            delete(Transaction).where(
                Transaction.account_id == account.id,
                Transaction.external_id.in_(vanished[start : start + LOOKUP_BATCH]),
            )
        )
