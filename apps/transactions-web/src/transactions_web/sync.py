"""Pulls data from providers into the database.

Each sync fetches a window of recent history and upserts it, so history older
than the window is kept. Pending transactions that a provider stops returning
are deleted, since they have either posted under a new id or been dropped.
"""

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

import httpx
from sqlalchemy import Engine, delete, or_, select
from sqlalchemy.orm import Session

from transactions_core import FetchResult, ProviderError, get_provider_class
from transactions_core import models as core
from transactions_core.security import DecryptionError, Encryptor

from .db import utcnow
from .models import Account, Connection, Link, Transaction

logger = logging.getLogger(__name__)

INITIAL_HISTORY = timedelta(days=90)
OVERLAP = timedelta(days=14)
"""How far before the last successful sync to re-fetch, to pick up late-posting and amended transactions."""
BACKGROUND_CHECK_PERIOD = timedelta(minutes=5)
"""How often the background task looks for links that are due a sync."""
LOOKUP_BATCH = 500
"""Transaction ids per lookup query, well under SQLite's limit on bound parameters."""
UNEXPECTED_ERROR = "An unexpected error occurred while syncing."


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
                start = link.last_synced_at - OVERLAP if link.last_synced_at else now - INITIAL_HISTORY
                provider_name, encrypted_credentials = link.provider, link.encrypted_credentials
                session.commit()

            result: FetchResult | None = None
            error: str | None = None
            try:
                result = await self._fetch(provider_name, encrypted_credentials, start, now)
            except ProviderError as e:
                error = str(e)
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
                        link.last_synced_at = now
                        link.last_sync_error = None
                        link.sync_issues = [issue.message for issue in result.issues]
                        session.commit()
                if error is not None and (link := session.get(Link, link_id)):
                    link.last_sync_error = error
                    session.commit()
            return True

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

    async def _fetch(
        self, provider_name: str, encrypted_credentials: str, start: datetime, end: datetime
    ) -> FetchResult:
        credentials = json.loads(self._encryptor.decrypt(encrypted_credentials))
        provider = get_provider_class(provider_name)(credentials, self._client)
        return await provider.fetch(start, end)


async def run_background_sync(service: SyncService, interval: timedelta) -> None:
    """Periodically sync links that are due. Runs until cancelled."""
    while True:
        try:
            await service.sync_due(interval)
        except Exception:
            logger.exception("Background sync failed")
        await asyncio.sleep(BACKGROUND_CHECK_PERIOD.total_seconds())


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


def _delete_vanished_pending(session: Session, account: Account, seen_external_ids: set[str]) -> None:
    session.execute(
        delete(Transaction).where(
            Transaction.account_id == account.id,
            Transaction.pending.is_(True),
            Transaction.external_id.not_in(seen_external_ids),
        )
    )
