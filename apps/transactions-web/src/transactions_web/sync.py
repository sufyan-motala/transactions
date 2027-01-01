"""Pulls data from providers into the database.

Each sync fetches a window of recent history and upserts it, so history older
than the window is kept. Pending transactions that a provider stops returning
are deleted, since they have either posted under a new id or been dropped.
"""

import asyncio
import json
import logging
import re
from collections import Counter
from collections.abc import AsyncIterator, Callable, Mapping, Sequence, Set
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import cache, lru_cache, partial
from itertools import product
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy import Engine, and_, delete, func, insert, or_, select, tuple_, update
from sqlalchemy.orm import Session, aliased

from transactions_core import (
    INVALID_DATA_CODE,
    INVALID_HISTORY_CODE,
    PARTIAL_FETCH_CODE,
    AuthenticationError,
    FetchResult,
    ProviderError,
    get_provider_class,
)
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
MISSED_HISTORY_PERIOD = timedelta(days=1)
"""How often to look for history missed while a bank had a problem. Each time costs an extra provider request, a bank
can stay broken for weeks, and providers limit requests per day."""
UNREADABLE_HISTORY_PERIOD = timedelta(days=14)
"""How long to keep looking for an account's missed history while the provider returns it malformed. It may never be
fixed, and each time costs a request."""
BACKGROUND_CHECK_PERIOD = timedelta(minutes=5)
"""How often the background task looks for links that are due a sync."""
MAX_CONCURRENT_DUE_SYNCS = 4
"""Links the background sync works on at once. Each can hold a large response in memory until it is stored."""
MAX_DUE_SYNCS_PER_USER = MAX_CONCURRENT_DUE_SYNCS - 1
"""How many of those may be one user's, so that slow links of one user always leave room for the others'."""
LOOKUP_BATCH = 500
"""Transaction ids per lookup query, well under SQLite's limit on bound parameters."""
WRITE_BATCH = 1000
"""Transactions written per statement."""
MAX_SAME_IDENTITY = 20
"""Accounts of one link sharing an id and currency beyond which none is matched as moved. Nobody has as many, and
comparing each with each would let a hostile server stall every user's sync."""
MAX_URL_LENGTH = 2048
"""Characters in an institution's URL or domain beyond which it is ignored when matching. Cut short, it could match
another bank's."""
MIN_SHARED_TRANSACTIONS = 3
"""Fewest posted transactions in common that show an account to be the same after its connection id and name changed."""
MISSED_HISTORY_WAITING = "Transactions missed earlier will be looked for within about a day."
MAX_HOLD = INITIAL_HISTORY - OVERLAP
"""Longest an account that may have moved is held back, counted from the stored one's last update. Once added, it gets
``INITIAL_HISTORY``, which must still reach back to then or transactions would be lost for good."""
EPOCH = datetime.fromtimestamp(0, UTC)
"""A balance date of 0, which a provider may send when it doesn't know the date."""
NEW_ACCOUNT_DELAYED_CODE = "client.new_account_delayed"
"""Issue code for an account left out of a sync because its older history could not be fetched."""
ACCOUNT_HELD_CODE = "client.account_held"
"""Issue code for an account left out of a sync because it may be a stored one that moved, which can't be told yet."""
UNEXPECTED_ERROR = "An unexpected error occurred while syncing."
FETCH_TIMEOUT = timedelta(minutes=5)
"""Longest a provider may take to fetch one link, retries included, so a hung provider can't hold the link's lock."""
RECONNECT_PERIOD = timedelta(days=1)
"""How long after connecting a link each sync checks whether it reconnects a revoked one. More than once, as the
provider may not answer the first time; not for long, as each check can cost a request."""
REVOKED_CHECK_TIMEOUT = timedelta(seconds=30)
"""Longest to wait for a provider to say whether an older link's credentials still work, while the user connects."""
TIMEOUT_ERROR = "The provider took too long to respond. It will be tried again at the next sync."
MAX_ISSUE_LENGTH = 300
"""Provider-reported issues are untrusted; longer ones are cut short before being stored."""
MAX_ERROR_LENGTH = 500
"""Provider error text is untrusted too; longer ones are cut short before being stored in ``last_sync_error``."""

_database_thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sync-database")
"""Runs the database work of syncs off the event loop, since storing a large sync takes seconds. One thread for all
links, so syncs never wait on each other for SQLite's single write lock, where they could time out."""


async def _in_database_thread[T](function: Callable[[], T], *, must_run: bool = False) -> T:
    """Run ``function``, which must open its own ``Session``: one can't be shared between threads.

    If cancelled, this still waits for a call that already started, so it can't outlive its link's lock or the engine.
    One that has not started is dropped, unless it ``must_run``.
    """
    call = _database_thread.submit(function)
    future = asyncio.wrap_future(call)
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        if must_run or not call.cancel():
            # Cancelled again while waiting, as an anyio cancel scope does, it keeps waiting.
            while not future.done():
                with suppress(asyncio.CancelledError):
                    await asyncio.wait([future])
        raise


@dataclass(frozen=True)
class _Attempt:
    """What a sync needs from its link, read when it starts."""

    provider_name: str
    encrypted_credentials: str
    now: datetime
    start: datetime
    clamped: bool
    """Whether ``start`` is later than the last sync calls for, because that is out of reach."""
    history_incomplete: bool
    history_due: bool
    just_connected: bool
    """Whether the link was connected within ``RECONNECT_PERIOD``."""
    first_data: bool
    """Whether no sync of the link has stored anything yet."""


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

        def create_link() -> int:
            with Session(self._engine) as session:
                link = Link(
                    user_id=user_id,
                    provider=provider_name,
                    encrypted_credentials=self._encryptor.encrypt(json.dumps(dict(credentials))),
                    created_at=utcnow(),
                )
                session.add(link)
                session.flush()
                link_id = link.id  # Read before the commit: a disconnect right after it makes reading it again fail.
                session.commit()
                return link_id

        link_id = await _in_database_thread(create_link, must_run=True)  # The token can't be claimed again.
        await self.sync_link(link_id)

    async def sync_user(self, user_id: int) -> bool:
        """Sync each of a user's links that was not synced within the cooldown.

        Returns whether any link was synced.
        """
        with Session(self._engine) as session:
            link_ids = session.scalars(select(Link.id).where(Link.user_id == user_id)).all()
        return await self._sync_each(link_ids, min_age=self._cooldown)

    async def sync_due(self, interval: timedelta) -> None:
        """Sync every link not attempted within ``interval``, or the cooldown if it is longer.

        Only ``MAX_CONCURRENT_DUE_SYNCS`` at a time: the next one starts as soon as any finishes. A link can take up to
        ``FETCH_TIMEOUT``, so one user's slow links must not hold up everyone else's: links that failed last time go
        last until they are overdue by another ``interval``, or a steady queue of others would keep them out for good.
        Users take turns, and none gets more than ``MAX_DUE_SYNCS_PER_USER`` at a time. Links not started within
        ``BACKGROUND_CHECK_PERIOD`` are left for the next call, so that those that became due meanwhile get their turn.
        """
        interval = max(interval, self._cooldown)
        cutoff = utcnow() - interval
        goes_last = and_(Link.last_sync_error.is_not(None), Link.last_sync_attempt_at >= cutoff - interval)
        longest_ago = (Link.last_sync_attempt_at.asc().nulls_first(), Link.id)
        turn = func.row_number().over(partition_by=(Link.user_id, goes_last), order_by=longest_ago)
        with Session(self._engine) as session:
            rows = session.execute(
                select(Link.id, Link.user_id)
                .where(or_(Link.last_sync_attempt_at.is_(None), Link.last_sync_attempt_at < cutoff))
                .order_by(goes_last, turn, *longest_ago)
            )
            waiting = {link_id: user_id for link_id, user_id in rows}
        running = Counter[int]()  # Per user.
        loop = asyncio.get_running_loop()
        last_start = loop.time() + BACKGROUND_CHECK_PERIOD.total_seconds()

        async def sync_in_turn() -> None:
            while loop.time() <= last_start:
                link_id = next((id_ for id_, user in waiting.items() if running[user] < MAX_DUE_SYNCS_PER_USER), None)
                if link_id is None:  # Any left are of users whose running syncs will be followed by them.
                    return
                user_id = waiting.pop(link_id)
                running[user_id] += 1
                try:
                    await self._sync_each([link_id], min_age=interval)
                finally:
                    running[user_id] -= 1

        await asyncio.gather(*(sync_in_turn() for _ in range(MAX_CONCURRENT_DUE_SYNCS)))

    async def sync_link(self, link_id: int, min_age: timedelta = timedelta(0)) -> bool:
        """Fetch and store a link's data, unless it was attempted less than ``min_age`` ago.

        Returns whether a sync was attempted. Failures are recorded on the link rather than raised.
        """
        async with self._link_lock(link_id):
            attempt = await _in_database_thread(lambda: self._begin(link_id, min_age))
            if attempt is None:
                return False
            now, start = attempt.now, attempt.start

            result: FetchResult | None = None
            history_issues: list[core.FetchIssue] = []
            error: str | None = None
            secrets: list[str] = []
            try:
                credentials = json.loads(self._encryptor.decrypt(attempt.encrypted_credentials))
                secrets = _secrets(credentials)
                provider = get_provider_class(attempt.provider_name)(credentials, self._client)
                deadline = asyncio.get_running_loop().time() + FETCH_TIMEOUT.total_seconds()
                async with asyncio.timeout_at(deadline):
                    fetched = await provider.fetch(start, now)
                if start > now - INITIAL_HISTORY:
                    if new := await _in_database_thread(lambda: self._new_accounts(link_id, fetched, now)):
                        # Up to the current time, or what posted since the first request would be left out.
                        fetched = await _with_initial_history(provider, fetched, new, utcnow(), deadline, secrets)
                    elif attempt.history_incomplete or await _in_database_thread(
                        lambda: self._returned_behind(link_id, fetched, start)
                    ):
                        if attempt.history_due:
                            await _in_database_thread(lambda: self._record_history_retry(link_id, attempt))
                            fetched, history_issues = await _with_missed_history(
                                provider, fetched, utcnow(), deadline, secrets
                            )
                        else:
                            history_issues = [core.FetchIssue(PARTIAL_FETCH_CODE, MISSED_HISTORY_WAITING)]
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

            await _in_database_thread(lambda: self._finish(link_id, attempt, result, history_issues, error, secrets))

        if attempt.just_connected and result is not None:
            # Without the lock: this may wait for another link's, whose sync may in turn wait for this one's.
            try:
                await self._replace_revoked_link(link_id, attempt, result.issues)
            except Exception:
                # The sync itself is already stored.
                logger.exception("Could not check whether link %s reconnects another", link_id)
        return True

    async def _replace_revoked_link(self, link_id: int, attempt: _Attempt, issues: list[core.FetchIssue]) -> None:
        """If the new link reconnects one whose credentials stopped working, continue the old one instead.

        Reconnecting takes a new setup token, and so makes a new link. Next to the old one, every transaction would
        show and count twice; disconnecting the old one would delete the history the new one can't fetch. A link whose
        credentials still work, or may, is left alone, since it can reach accounts that the new one doesn't.
        """
        for old_id, old_credentials in await _in_database_thread(
            lambda: self._links_sharing_accounts(link_id, attempt, issues)
        ):
            # Right after connecting, the old link's last sync may predate the revocation, so always ask then.
            if not attempt.first_data and await self._just_synced(old_id):
                continue
            if not await self._is_revoked(attempt.provider_name, old_credentials):
                continue
            if await _in_database_thread(
                partial(self._merge_into, old_id, old_credentials, link_id, attempt, issues), must_run=True
            ):
                return

    async def _just_synced(self, link_id: int) -> bool:
        """Whether the link synced within the cooldown, which shows that its credentials work without a request."""

        def check() -> bool:
            with Session(self._engine) as session:
                link = session.get(Link, link_id)
                return (
                    link is not None
                    and link.last_sync_error is None
                    and link.last_sync_attempt_at is not None
                    and utcnow() - link.last_sync_attempt_at < self._cooldown
                )

        async with self._link_lock(link_id):  # Links sync side by side, so its sync may still be running.
            return await _in_database_thread(check)

    def _links_sharing_accounts(
        self, link_id: int, attempt: _Attempt, issues: list[core.FetchIssue]
    ) -> list[tuple[int, str]]:
        """The id and encrypted credentials of the user's older links to an account of this one, last synced first.

        Links that hide every account in common are left out if another shows one: continuing a link shows it, so its
        history would show next to the other's. An account whose connection id changed meanwhile counts as shared, by
        the same rule that moves it when the links are merged. ``issues`` are those of this link's last sync.
        """
        with Session(self._engine) as session:
            if (link := _attempted_link(session, link_id, attempt)) is None:
                return []
            # Ids are only unique within a provider's server, so the institution and currency must match too.
            identity = (Connection.external_id, Connection.institution_id, Account.external_id, Account.currency)
            accounts = select(*identity).join(Account, Account.connection_id == Connection.id)
            own = {tuple(row) for row in session.execute(accounts.where(Connection.link_id == link_id))}
            others = session.scalars(
                select(Link)
                .where(
                    Link.user_id == link.user_id,
                    Link.provider == link.provider,
                    tuple_(Link.created_at, Link.id) < (link.created_at, link.id),
                )
                .order_by(Link.last_synced_at.desc().nulls_last(), Link.created_at.desc(), Link.id.desc())
            ).all()
            if not others:
                return []
            fetched = _stored_result(session, link_id, issues)

            def shared(other: Link) -> list[bool]:
                """For each account in common, whether the other link shows it."""
                rows = session.execute(
                    accounts.add_columns(Connection.hidden, Account.hidden).where(Connection.link_id == other.id)
                )
                hidden = [
                    connection_hidden or account_hidden
                    for *key, connection_hidden, account_hidden in rows
                    if tuple(key) in own
                ]
                hidden += [old.hidden or row.hidden for old, row, _ in _moved_accounts(session, other.id, fetched)]
                return [not other.hidden and not is_hidden for is_hidden in hidden]

            sharing = [(other, shows) for other in others if (shows := shared(other))]
            shown = [(other, shows) for other, shows in sharing if any(shows)]
            return [(other.id, other.encrypted_credentials) for other, _ in shown or sharing]

    async def _is_revoked(self, provider_name: str, encrypted_credentials: str) -> bool:
        """Whether the provider rejects the credentials, or they can't be decrypted. Any other failure may pass."""
        try:
            credentials = json.loads(self._encryptor.decrypt(encrypted_credentials))
            now = utcnow()
            async with asyncio.timeout(REVOKED_CHECK_TIMEOUT.total_seconds()):
                await get_provider_class(provider_name)(credentials, self._client).fetch(now, now)
        except (AuthenticationError, DecryptionError):
            return True
        except (TimeoutError, ProviderError):
            return False
        except Exception:
            logger.exception("Unexpected error checking a link's credentials")
        return False

    def _merge_into(
        self, old_id: int, old_credentials: str, link_id: int, attempt: _Attempt, issues: list[core.FetchIssue]
    ) -> bool:
        """Give the old link the new one's credentials and data, and delete the new one.

        Does nothing and returns ``False`` if either changed meanwhile. All in one transaction and without fetching
        anything again, since that could fail and lose what only the new link had. ``issues`` are those of the new
        link's last sync.
        """
        with Session(self._engine) as session:
            new, old = _attempted_link(session, link_id, attempt), session.get(Link, old_id)
            if new is None or old is None or old.encrypted_credentials != old_credentials:
                return False
            fetched = _stored_result(session, link_id, issues)
            try:
                _follow_moved_accounts(session, old, fetched)  # First, so what is hidden is compared by the same ids.
                old_connections = _connections_by_key(session, old_id)
                old_accounts = _accounts_by_key(session, old_id)
                store_result(
                    session,
                    old,
                    fetched,
                    attempt.now,
                    first_seen=_first_seen(session, link_id),
                    just_fetched=False,  # Everything the new link stored, maybe not all from its last sync.
                )
                _lock_link(session, new)  # Or its credentials would live on in the old link after a disconnect.
            except LinkGoneError:
                session.rollback()
                return False
            _merge_hidden(session, old, new, old_connections, old_accounts, new_is_unseen=attempt.first_data)
            new_accounts = _accounts_by_key(session, link_id)
            for key, account in _accounts_by_key(session, old_id).items():
                account.uncovered = key not in new_accounts or new_accounts[key].uncovered
                if key in new_accounts and new_accounts[key].behind_since and not account.behind_since:
                    # The new link didn't get its history either, so it is missing since the old one's last sync.
                    synced = old.last_synced_at if key in old_accounts else None
                    account.behind_since = synced or new_accounts[key].behind_since
                    account.last_updated_at = None if synced else new_accounts[key].last_updated_at

            old.encrypted_credentials = new.encrypted_credentials
            old.last_sync_attempt_at = new.last_sync_attempt_at
            if old.last_synced_at and old.last_synced_at < new.created_at - INITIAL_HISTORY + OVERLAP:
                # The new link's first sync didn't reach back to this one's last, so make it due to fetch the rest.
                old.last_sync_attempt_at = None
            else:
                old.last_synced_at = new.last_synced_at
            old.last_sync_error = new.last_sync_error
            old.sync_issues = new.sync_issues
            old.history_incomplete = new.history_incomplete
            old.history_retried_at = new.history_retried_at
            session.delete(new)
            session.commit()
            return True

    def _begin(self, link_id: int, min_age: timedelta) -> _Attempt | None:
        """Record a sync attempt, unless the link is gone or was attempted less than ``min_age`` ago."""
        with Session(self._engine) as session:
            link = session.get(Link, link_id)
            now = utcnow()
            if link is None or (link.last_sync_attempt_at and now - link.last_sync_attempt_at < min_age):
                return None
            try:
                _lock_link(session, link)
            except LinkGoneError:
                return None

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
            else:
                start, clamped = now - INITIAL_HISTORY, False
            attempt = _Attempt(
                provider_name=link.provider,
                encrypted_credentials=link.encrypted_credentials,
                now=now,
                start=start,
                clamped=clamped,
                history_incomplete=link.history_incomplete,
                just_connected=now - link.created_at < RECONNECT_PERIOD,
                first_data=link.last_synced_at is None and not link.sync_issues,
                history_due=not link.history_retried_at or now - link.history_retried_at >= MISSED_HISTORY_PERIOD,
            )
            session.commit()
            return attempt

    def _finish(
        self,
        link_id: int,
        attempt: _Attempt,
        result: FetchResult | None,
        history_issues: list[core.FetchIssue],
        error: str | None,
        secrets: list[str],
    ) -> None:
        """Store what a sync fetched, or why it failed."""
        with Session(self._engine) as session:
            # The link may have been disconnected while fetching.
            if result is not None and (link := _attempted_link(session, link_id, attempt)):
                try:
                    result = _hold_back_undescribed(session, link, result, attempt.now)
                    known = {row.id for row in _accounts_by_key(session, link_id).values()}
                    store_result(session, link, result, attempt.now)
                    _record_behind(session, link, result, history_issues, attempt.now, known)
                    # An older window that failed is only refetched if the next sync starts before it, so
                    # leave the watermark where it was until a sync gets the full history. Once the start is
                    # clamped, anything older is out of reach anyway, so advance rather than retry forever.
                    if attempt.clamped or not any(issue.code == PARTIAL_FETCH_CODE for issue in result.issues):
                        link.last_synced_at = attempt.now
                    link.last_sync_error = None
                    issues = list(dict.fromkeys([*result.issues, *history_issues]))
                    link.history_incomplete = _misses_history(issues, attempt.history_incomplete)
                    link.sync_issues = [redact(issue.message, secrets)[:MAX_ISSUE_LENGTH] for issue in issues]
                    session.commit()
                except LinkGoneError:
                    session.rollback()
                except Exception:
                    logger.exception("Could not store sync of link %s", link_id)
                    session.rollback()
                    error = UNEXPECTED_ERROR
            if error is not None:
                # A single statement: the link may be disconnected between reading and writing it.
                session.execute(
                    update(Link)
                    .where(Link.id == link_id, Link.encrypted_credentials == attempt.encrypted_credentials)
                    .values(last_sync_error=error)
                )
                session.commit()

    def _record_history_retry(self, link_id: int, attempt: _Attempt) -> None:
        """Committed before the request, so it counts towards the daily limit even if storing fails."""
        with Session(self._engine) as session:
            session.execute(
                update(Link)
                .where(Link.id == link_id, Link.encrypted_credentials == attempt.encrypted_credentials)
                .values(history_retried_at=attempt.now)
            )
            session.commit()

    def _new_accounts(self, link_id: int, result: FetchResult, now: datetime) -> list[core.Account]:
        """The fetched accounts not stored yet, such as those of a bank added to the link after connecting it.

        Includes stored ones that the link's credentials did not return before, since it was reconnected, and ones that
        moved to another connection id: the bank may have been broken until then, without the provider naming it.
        Leaves out those that would not be stored, so they cost no request.
        """
        with Session(self._engine) as session:
            stored = {
                (connection_id, account_id)
                for connection_id, account_id in session.execute(
                    select(Connection.external_id, Account.external_id)
                    .join(Account, Account.connection_id == Connection.id)
                    .where(Connection.link_id == link_id, Account.uncovered.is_(False))
                )
            }
            if link := session.get(Link, link_id):
                result = _hold_back_undescribed(session, link, result, now)
        return [account for account in result.accounts if (account.connection_id, account.id) not in stored]

    def _returned_behind(self, link_id: int, result: FetchResult, start: datetime) -> bool:
        """Whether ``result``, fetched from ``start``, has a stored account again that missed syncs it doesn't cover.

        Such as one held back until the server returned it under its old connection id again. One that still has a
        problem doesn't count, as a longer fetch would be repeated until that is fixed, nor does any if ``result``
        is itself incomplete, as a longer fetch would be too. ``behind_since`` stays until a sync without either.
        """
        if any(issue.code == PARTIAL_FETCH_CODE for issue in result.issues):
            return False
        with Session(self._engine) as session:
            stored = _accounts_by_key(session, link_id)
            return any(
                row.behind_since is not None and row.behind_since - OVERLAP < start
                for key in _without_problems(result.accounts, result.issues)
                if (row := stored.get(key))
            )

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
    provider: Provider,
    result: FetchResult,
    new: list[core.Account],
    now: datetime,
    deadline: float,
    secrets: Sequence[str],
) -> FetchResult:
    """``result`` fetched again as far back as a first sync goes, for the sake of its ``new`` accounts.

    If that fails, ``result`` without those accounts: once stored they would no longer be new, and their
    history would never be fetched. The next sync tries again.
    """
    longer = await _fetch_initial_history(provider, now, deadline, secrets)
    if isinstance(longer, FetchResult):
        return longer
    new_keys = {(account.connection_id, account.id) for account in new}
    # One issue per account, so vanished pending transactions of the other accounts are still removed.
    issues = [
        core.FetchIssue(
            code=NEW_ACCOUNT_DELAYED_CODE,
            message=f"New accounts are added once their history can be fetched: {account.name}. {longer}",
            connection_id=account.connection_id,
            account_id=account.id,
        )
        for account in new
    ]
    return replace(
        result,
        accounts=[account for account in result.accounts if (account.connection_id, account.id) not in new_keys],
        issues=[*result.issues, *issues],
    )


async def _with_missed_history(
    provider: Provider, result: FetchResult, now: datetime, deadline: float, secrets: Sequence[str]
) -> tuple[FetchResult, list[core.FetchIssue]]:
    """``result`` plus what a fetch as far back as a first sync goes adds to it, and the issues of that fetch.

    A bank that needs attention can stop reporting while syncs of the link still succeed. What it posted meanwhile
    arrives once it is fixed, dated before the usual window. This is a second request, so that the link's other
    banks still get the usual window if the longer one fails. Its issues are kept apart because they must not hold
    back the removal of vanished pending transactions, which the usual window covers: one may be a general notice
    that the date range is long, which would come back every time until the bank is fixed.
    """
    longer = await _fetch_initial_history(provider, now, deadline, secrets)
    if not isinstance(longer, FetchResult):
        return result, [core.FetchIssue(PARTIAL_FETCH_CODE, f"Transactions missed earlier were not fetched: {longer}")]
    # A pending transaction can post under a new id between the two requests. Kept from the first, it would show twice.
    returned = {(account.connection_id, account.id) for account in longer.accounts}
    complete = _with_complete_lists(returned, longer.issues)
    still_there = {(row.connection_id, row.account_id, row.id) for row in longer.transactions}
    earlier = [
        row
        for row in result.transactions
        if not row.pending
        or (row.connection_id, row.account_id) not in complete
        or (row.connection_id, row.account_id, row.id) in still_there
    ]
    # Storing takes the last copy of a repeated record, so the later fetch wins.
    merged = replace(
        result,
        connections=[*result.connections, *longer.connections],
        accounts=[*result.accounts, *longer.accounts],
        transactions=[*earlier, *longer.transactions],
    )
    left_out = [
        core.FetchIssue(
            code=INVALID_HISTORY_CODE,
            message=f"Transactions missed earlier were not returned: {account.name}.",
            connection_id=account.connection_id,
            account_id=account.id,
        )
        for account in result.accounts
        if (account.connection_id, account.id) not in returned
    ]
    return merged, [*longer.issues, *left_out]


async def _fetch_initial_history(
    provider: Provider, now: datetime, deadline: float, secrets: Sequence[str]
) -> FetchResult | str:
    """Everything as far back as a first sync goes, or why it could not be fetched in full. Never raises.

    The reason is cut short, as it is copied into each new account's issue and a server can send megabytes. It is
    redacted first: ``redact`` would miss a credential that was cut in two.
    """
    try:
        async with asyncio.timeout_at(deadline):
            result = await provider.fetch(now - INITIAL_HISTORY, now)
    except TimeoutError:
        return TIMEOUT_ERROR
    except ProviderError as e:
        return redact(str(e), secrets)[:MAX_ISSUE_LENGTH]
    except Exception:
        logger.exception("Unexpected error fetching older history")
        return UNEXPECTED_ERROR
    gap = next((issue.message for issue in result.issues if issue.code == PARTIAL_FETCH_CODE), None)
    return result if gap is None else redact(gap, secrets)[:MAX_ISSUE_LENGTH]


def _misses_history(issues: Sequence[core.FetchIssue], missed_before: bool) -> bool:
    """Whether a sync that reported ``issues`` leaves transactions missing that a longer fetch may recover."""
    # Older history was not fetched, so what was missing before still is.
    unfetched = (PARTIAL_FETCH_CODE, NEW_ACCOUNT_DELAYED_CODE, ACCOUNT_HELD_CODE)
    if missed_before and any(issue.code in unfetched for issue in issues):
        return True
    # Otherwise only problems of a bank or account count, not general notices. A malformed record would come back
    # with every longer fetch, a malformed list is tracked per account by ``behind_since``, and a delayed or held
    # account gets its history when it is added.
    ignored = (INVALID_DATA_CODE, INVALID_HISTORY_CODE, NEW_ACCOUNT_DELAYED_CODE, ACCOUNT_HELD_CODE)
    return any((issue.connection_id or issue.account_id) and issue.code not in ignored for issue in issues)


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


class LinkGoneError(Exception):
    """The link was disconnected while it was being synced."""


def _attempted_link(session: Session, link_id: int, attempt: _Attempt) -> Link | None:
    """The link ``attempt`` was made for, unless it was disconnected since.

    SQLite gives a deleted newest row's id to the next one, so the id alone could find another user's link. Encrypted
    credentials are different for every link, even with the same credentials.
    """
    return session.scalars(
        select(Link).where(Link.id == link_id, Link.encrypted_credentials == attempt.encrypted_credentials)
    ).one_or_none()


def _connections_by_key(session: Session, link_id: int) -> dict[str, Connection]:
    """The link's stored connections by external id."""
    return {row.external_id: row for row in session.scalars(select(Connection).where(Connection.link_id == link_id))}


def _accounts_by_key(session: Session, link_id: int) -> dict[tuple[str, str], Account]:
    """The link's stored accounts by external (connection id, account id)."""
    rows = session.execute(
        select(Connection.external_id, Account)
        .join(Account, Account.connection_id == Connection.id)
        .where(Connection.link_id == link_id)
    )
    return {(connection_id, account.external_id): account for connection_id, account in rows}


def _merge_hidden(
    session: Session,
    old: Link,
    new: Link,
    old_connections: dict[str, Connection],
    old_accounts: dict[tuple[str, str], Account],
    *,
    new_is_unseen: bool,
) -> None:
    """Set what is hidden on ``old``, which now also holds everything of ``new``, so that the same accounts show.

    ``old_connections`` and ``old_accounts`` are those that ``old`` had by itself. What both links have is hidden only
    if it is on both, since one copy may be hidden as a duplicate of the other. A link or connection that is shown
    for the other link's sake passes its hiding on to what is below it.

    If the user has not seen the new link yet (``new_is_unseen``), its copies being shown is not their choice, so the
    old connections' and accounts' own settings stay. The link itself is shown, as they just connected it.
    """
    new_connections, new_accounts = _connections_by_key(session, new.id), _accounts_by_key(session, new.id)
    hidden = old.hidden and new.hidden
    in_old = {key: row.hidden or (old.hidden and not hidden) for key, row in old_connections.items()}
    in_new = {key: row.hidden or (new.hidden and not hidden) for key, row in new_connections.items()}
    if new_is_unseen:
        in_new |= {key: row.hidden for key, row in old_connections.items() if key in new_connections}
    old.hidden = hidden
    connections = _connections_by_key(session, old.id)
    for key, connection in connections.items():
        connection.hidden = in_old.get(key, True) and in_new.get(key, True)

    def hidden_in(accounts: dict[tuple[str, str], Account], above: dict[str, bool]) -> dict[tuple[str, str], bool]:
        return {key: row.hidden or (above[key[0]] and not connections[key[0]].hidden) for key, row in accounts.items()}

    account_in_old, account_in_new = hidden_in(old_accounts, in_old), hidden_in(new_accounts, in_new)
    if new_is_unseen:
        account_in_new |= {key: row.hidden for key, row in old_accounts.items() if key in new_accounts}
    for key, account in _accounts_by_key(session, old.id).items():
        account.hidden = account_in_old.get(key, True) and account_in_new.get(key, True)


def _first_seen(session: Session, link_id: int) -> dict[tuple[str, str, str], datetime]:
    """When each of the link's transactions was first seen, by external (connection id, account id, id)."""
    rows = session.execute(
        select(Connection.external_id, Account.external_id, Transaction.external_id, Transaction.first_seen_at)
        .join(Account, Account.connection_id == Connection.id)
        .join(Transaction, Transaction.account_id == Account.id)
        .where(Connection.link_id == link_id)
    )
    return {
        (connection_id, account_id, external_id): seen_at for connection_id, account_id, external_id, seen_at in rows
    }


def _stored_result(session: Session, link_id: int, issues: list[core.FetchIssue]) -> FetchResult:
    """Everything stored for a link, as if it had just been fetched with ``issues``."""
    transactions = session.execute(
        select(Connection.external_id, Account.external_id, Transaction)
        .join(Account, Account.connection_id == Connection.id)
        .join(Transaction, Transaction.account_id == Account.id)
        .where(Connection.link_id == link_id)
    )
    return FetchResult(
        connections=[
            core.Connection(
                id=key, name=row.name, institution_id=row.institution_id, institution_url=row.institution_url
            )
            for key, row in _connections_by_key(session, link_id).items()
        ],
        accounts=[
            core.Account(
                id=account_id,
                connection_id=connection_id,
                name=row.name,
                currency=row.currency,
                balance=row.balance,
                balance_date=row.balance_date,
                available_balance=row.available_balance,
                extra=row.extra,
            )
            for (connection_id, account_id), row in _accounts_by_key(session, link_id).items()
        ],
        transactions=[
            core.Transaction(
                id=row.external_id,
                connection_id=connection_id,
                account_id=account_id,
                amount=row.amount,
                description=row.description,
                posted_at=row.posted_at,
                transacted_at=row.transacted_at,
                pending=row.pending,
                payee=row.payee,
                memo=row.memo,
                extra=row.extra,
            )
            for connection_id, account_id, row in transactions
        ],
        issues=issues,
    )


def _lock_link(session: Session, link: Link) -> None:
    """Take the write lock with a write that changes nothing, so the link can't be disconnected before the commit.

    Raises ``LinkGoneError`` if it already was.
    """
    locked = session.scalars(
        update(Link)
        .where(Link.id == link.id, Link.encrypted_credentials == link.encrypted_credentials)
        .values(encrypted_credentials=Link.encrypted_credentials)
        .returning(Link.id)
        .execution_options(synchronize_session=False)
    ).all()
    if not locked:
        raise LinkGoneError


def store_result(
    session: Session,
    link: Link,
    result: FetchResult,
    now: datetime,
    first_seen: Mapping[tuple[str, str, str], datetime] | None = None,
    *,
    just_fetched: bool = True,
) -> None:
    """``first_seen`` is for transactions first seen before ``now``, by external (connection id, account id, id).

    ``just_fetched`` is whether all accounts of ``result`` were fetched in the sync that reported its issues.
    """
    _follow_moved_accounts(session, link, result)
    # Before the first write, which locks SQLite for every other writer until the commit.
    changes = _transaction_changes(session, link, result, now, first_seen or {})
    _lock_link(session, link)
    connections = _upsert_connections(session, link, result.connections)
    accounts = _upsert_accounts(session, link, connections, result.accounts)
    seen = _upsert_transactions(session, accounts, changes)

    complete = _with_complete_lists(accounts.keys(), result.issues, just_fetched=just_fetched)
    for key, account in accounts.items():
        if key in complete:
            _delete_vanished_pending(session, account, seen[account.id])


def _with_complete_lists(
    accounts: Set[tuple[str, str]], issues: Sequence[core.FetchIssue], *, just_fetched: bool = True
) -> set[tuple[str, str]]:
    """The ``accounts``, by (connection id, account id), whose missing pending transactions have really vanished.

    A reported problem may mean the transaction lists it covers are incomplete: an account's, every account of a
    connection, or, when it names neither, every account. ``just_fetched`` is as for ``store_result``.
    """
    if any(not issue.connection_id and not issue.account_id for issue in issues):
        return set()
    connections_with_issues = {issue.connection_id for issue in issues if issue.connection_id and not issue.account_id}
    # A held account isn't stored, and its id may be another connection's account's too.
    account_issues = {
        (issue.connection_id, issue.account_id)
        for issue in issues
        if issue.account_id and issue.code != ACCOUNT_HELD_CODE
    }
    # Account ids are only unique within a connection. An issue that names no fetched account may mean one returned
    # under another connection id, so it counts for every account with that id: keeping a pending transaction too long
    # does less harm than removing one. In the sync that reported it, a delayed account's issue is only
    # about its own connection; a merge's stored accounts may include one it was fetched without.
    settled = accounts if just_fetched else set()
    ignored = (ACCOUNT_HELD_CODE, NEW_ACCOUNT_DELAYED_CODE) if just_fetched else (ACCOUNT_HELD_CODE,)
    ids_with_issues = {
        issue.account_id
        for issue in issues
        if issue.account_id and issue.code not in ignored and (issue.connection_id, issue.account_id) not in settled
    }
    return {
        (connection_id, account_id)
        for connection_id, account_id in accounts
        if (connection_id, account_id) not in account_issues
        and account_id not in ids_with_issues
        and connection_id not in connections_with_issues
    }


def _moved_accounts(session: Session, link_id: int, result: FetchResult) -> list[tuple[Connection, Account, str]]:
    """Stored accounts that ``result`` has under another connection id: (its connection, the account, the new id).

    It happens when a SimpleFIN server starts to support protocol v2: v1 had no connection ids, so the institution's
    id is used as one instead.

    Account ids need only be unique within a connection, and moving the wrong account would overwrite its history. So
    one only moves from such a stand-in id to a real one, if its old connection is gone from ``result``, its name,
    currency and institution are the same, and no other account matches. One that was renamed too must have
    transactions in common instead.
    """
    gone = _gone_stand_ins(session, link_id, result)
    if not gone:
        return []

    stored = _accounts_by_key(session, link_id)
    described = {row.id: row for row in result.connections if row.id != row.institution_id}
    # By key first: a provider may repeat an account.
    new = {(a.connection_id, a.id): a for a in result.accounts if (a.connection_id, a.id) not in stored}
    by_identity: dict[tuple[str, str], list[core.Account]] = {}
    for account in new.values():
        by_identity.setdefault((account.id, account.currency), []).append(account)

    @cache  # Many accounts can share a pair of connections.
    def same_institution(old_id: str, new_id: str) -> bool:
        return new_id in described and _same_institution(gone[old_id], described[new_id])

    matches: list[tuple[Connection, Account, str]] = []
    renamed: list[tuple[Connection, Account, str]] = []
    for identity, rows in _by_identity(stored, gone).items():
        accounts = by_identity.get(identity, [])
        if max(len(rows), len(accounts)) > MAX_SAME_IDENTITY:
            continue
        for (old, row), account in product(rows, accounts):
            if same_institution(old.external_id, account.connection_id):
                (matches if account.name == row.name else renamed).append((old, row, account.connection_id))
    # Accounts that match by name are settled, whatever else they resemble.
    old_named = {row.id for _, row, _ in matches}
    new_named = {(new_id, row.external_id) for _, row, new_id in matches}
    renamed = [
        (old, row, new_id)
        for old, row, new_id in renamed
        if row.id not in old_named and (new_id, row.external_id) not in new_named
    ]
    matches += _with_shared_transactions(session, renamed, result)
    old_uses = Counter(row.id for _, row, _ in matches)
    new_uses = Counter((new_id, row.external_id) for _, row, new_id in matches)
    return [
        (old, row, new_id)
        for old, row, new_id in matches
        if old_uses[row.id] == 1 and new_uses[(new_id, row.external_id)] == 1
    ]


def _by_identity(
    stored: dict[tuple[str, str], Account], gone: dict[str, Connection]
) -> dict[tuple[str, str], list[tuple[Connection, Account]]]:
    """The stored accounts of the ``gone`` connections, with their connection, by (account id, currency)."""
    rows: dict[tuple[str, str], list[tuple[Connection, Account]]] = {}
    for (connection_id, account_id), row in stored.items():
        if connection := gone.get(connection_id):
            rows.setdefault((account_id, row.currency), []).append((connection, row))
    return rows


def _gone_stand_ins(session: Session, link_id: int, result: FetchResult) -> dict[str, Connection]:
    """Stored connections under an institution's id in place of a connection id, which ``result`` says nothing of."""
    present = {connection.id for connection in result.connections}
    present |= {account.connection_id for account in result.accounts}
    present |= {issue.connection_id for issue in result.issues if issue.connection_id}
    connections = _connections_by_key(session, link_id)
    return {key: row for key, row in connections.items() if key not in present and key == row.institution_id}


def _record_behind(
    session: Session,
    link: Link,
    result: FetchResult,
    history_issues: list[core.FetchIssue],
    now: datetime,
    known: set[int],
) -> None:
    """Update how current the link's accounts are after storing ``result``, before ``last_synced_at`` moves.

    ``known`` has the row ids of the accounts stored before.
    """
    # A malformed record that only the longer fetch has would come back with every one, so don't ask again for it.
    malformed = (INVALID_DATA_CODE, INVALID_HISTORY_CODE)
    issues = [*result.issues, *(issue for issue in history_issues if issue.code not in malformed)]
    # Older history that some account missed was not fetched. Which account isn't known, so it may be any.
    unfetched = any(issue.code in (PARTIAL_FETCH_CODE, NEW_ACCOUNT_DELAYED_CODE) for issue in issues)
    updated = set() if unfetched else _without_problems(result.accounts, issues)
    # A whole list may be readable next time, but only an account that missed something needs it.
    readable = _without_problems(result.accounts, _unreadable(history_issues))
    readable_now = _without_problems(result.accounts, _unreadable(result.issues))
    fetched = {(account.connection_id, account.id) for account in result.accounts}
    for key, row in _accounts_by_key(session, link.id).items():
        if key in updated and key not in readable:
            if row.behind_since is not None:
                row.last_updated_at = now
                row.unreadable_since = since = row.unreadable_since or now
                if now - since >= UNREADABLE_HISTORY_PERIOD:
                    row.behind_since = None  # But not the other, or another account's tries would start these over.
        elif key in updated:
            row.behind_since = row.unreadable_since = row.last_updated_at = None
        elif row.id not in known and key in fetched - readable_now:
            # New, so there is no last sync to count from: all that a first sync fetches is missing.
            row.behind_since = now - INITIAL_HISTORY + OVERLAP
            row.last_updated_at = now
        elif row.behind_since is None:
            row.behind_since = link.last_synced_at or now


def _unreadable(issues: Sequence[core.FetchIssue]) -> list[core.FetchIssue]:
    return [issue for issue in issues if issue.code == INVALID_HISTORY_CODE]


def _without_problems(accounts: Sequence[core.Account], issues: Sequence[core.FetchIssue]) -> set[tuple[str, str]]:
    """The (connection id, account id) of each account that no issue names, nor its connection.

    A general notice doesn't count, as it may be about any bank or none.
    """
    problems = {(issue.connection_id or None, issue.account_id or None) for issue in issues}
    return {
        (account.connection_id, account.id)
        for account in accounts
        if problems.isdisjoint({(account.connection_id, account.id), (None, account.id), (account.connection_id, None)})
    }


def _hold_back_undescribed(session: Session, link: Link, result: FetchResult, now: datetime) -> FetchResult:
    """``result`` without the new accounts that may be stored ones that moved, but can't be matched to them yet.

    A move is only recognised once the new connection is described. An account stored under it before then is never
    matched again, so all its transactions would show and count twice for good. One with the id and currency of an
    account whose stand-in connection is gone waits for the description instead, up to ``MAX_HOLD`` after that
    account's own last update, as its bank may have been broken or missing long before the move: from then on, some
    transactions counting twice is better than losing others.
    """
    gone = _gone_stand_ins(session, link.id, result)
    if not gone:
        return result
    stored = _accounts_by_key(session, link.id)
    synced = link.last_synced_at or now
    candidates = {
        identity: rows for identity, rows in _by_identity(stored, gone).items() if len(rows) <= MAX_SAME_IDENTITY
    }

    def may_be(account: core.Account, row: Account) -> bool:
        # One that still misses older history may be behind since long before its last update, or before it was stored.
        since = row.behind_since or synced
        since = max(since, row.last_updated_at or since)
        # A broken bank may be returned without a problem being named, but then its balance is out of date until it
        # works again. One that is still as old may be of an unused account, and a date of 0 says nothing.
        if account.balance_date > row.balance_date > EPOCH:
            since = min(since, row.balance_date)
        return now - since < MAX_HOLD

    described = {connection.id for connection in result.connections}
    held = {
        (account.connection_id, account.id): account
        for account in result.accounts
        if account.connection_id not in described
        and (account.connection_id, account.id) not in stored
        and any(may_be(account, row) for _, row in candidates.get((account.id, account.currency), []))
    }
    if not held:
        return result
    issues = [
        core.FetchIssue(
            code=ACCOUNT_HELD_CODE,
            message=f"Not updated until the provider describes its bank: {account.name}.",
            connection_id=connection_id,
            account_id=account_id,
        )
        for (connection_id, account_id), account in held.items()
    ]
    kept = [account for account in result.accounts if (account.connection_id, account.id) not in held]
    return replace(result, accounts=kept, issues=[*result.issues, *issues])


def _with_shared_transactions(
    session: Session, candidates: list[tuple[Connection, Account, str]], result: FetchResult
) -> list[tuple[Connection, Account, str]]:
    """The candidates whose posted transactions show that both are the same account.

    Ids need only be unique within an account, so a few in common, such as a monthly fee, may be a coincidence. At least
    ``MIN_SHARED_TRANSACTIONS`` must be in both, on more than one date. Each id in both must have the same amount and
    date. Between the dates where both have transactions, most of either's must be in both. This misses quiet accounts
    and some amended ones, but a wrong match would mix two histories. Pending ones don't count, since they change when
    they post.
    """
    if not candidates:
        return []
    fetched: dict[tuple[str, str], dict[str, core.Transaction]] = {
        (new_id, row.external_id): {} for _, row, new_id in candidates
    }
    for transaction in result.transactions:
        if (of_account := fetched.get((transaction.connection_id, transaction.account_id))) is not None:
            of_account[transaction.id] = transaction  # The last copy of a repeated one wins, as when storing.

    @lru_cache(maxsize=1)  # Candidates of one account follow each other.
    def posted(account_id: int) -> dict[str, tuple[datetime | None, Decimal]]:
        rows = session.execute(
            select(Transaction.external_id, Transaction.posted_at, Transaction.amount).where(
                Transaction.account_id == account_id, Transaction.pending.is_(False)
            )
        )
        return {key: (posted_at, amount) for key, posted_at, amount in rows}

    def is_same(row: Account, new_id: str) -> bool:
        new = {
            key: (transaction.posted_at, transaction.amount)
            for key, transaction in fetched[new_id, row.external_id].items()
            if not transaction.pending
        }
        old = posted(row.id)
        shared = old.keys() & new.keys()
        dates = {posted_at.date() for key in shared if (posted_at := old[key][0])}
        if len(shared) < MIN_SHARED_TRANSACTIONS or len(dates) < 2 or any(old[key] != new[key] for key in shared):
            return False
        old_dates, new_dates = (
            [posted_at.date() for posted_at, _ in side.values() if posted_at] for side in (old, new)
        )
        start, end = max(min(old_dates), min(new_dates)), min(max(old_dates), max(new_dates))
        return all(
            2 * len(shared)
            > sum(posted_at is None or start <= posted_at.date() <= end for posted_at, _ in side.values())
            for side in (old, new)
        )

    return [(old, row, new_id) for old, row, new_id in candidates if is_same(row, new_id)]


def _same_institution(old: Connection, new: core.Connection) -> bool:
    """Whether both name the same institution, by id or by host: SimpleFIN v1 often has a domain in place of an id.

    Banks can share a host, so URLs on the same one that both go past it must then agree.
    """
    if old.institution_id and old.institution_id == new.institution_id:
        return True
    host = _host(new.institution_url)
    # An id that is a URL is the v1 ``sfin-url``. It names the SimpleFIN server, which may be the bank's own, so it
    # only counts when nothing else names the bank.
    domain = None if "//" in (old.institution_id or "") else old.institution_id
    old_url = old.institution_url or old.institution_id
    if len(old_url or "") > MAX_URL_LENGTH:  # Its page can't be compared, so it must not pass by its domain.
        return False
    if host is None or host not in (_host(domain), _host(old_url)):
        return False
    if _host(old_url) != host:  # Matched by domain: pages on different hosts say nothing about each other.
        return True
    pages = {_page(old_url), _page(new.institution_url)} - {""}
    return len(pages) <= 1


def _page(url: str | None) -> str:
    """What a URL or bare domain says beyond its host: path, query and fragment."""
    if not url:
        return ""
    try:
        parts = urlsplit(url if "//" in url else f"//{url}")
    except ValueError:
        return ""
    query = f"?{parts.query}" if parts.query else ""
    fragment = f"#{parts.fragment}" if parts.fragment else ""
    return parts.path.rstrip("/") + query + fragment


def _host(url: str | None) -> str | None:
    """The host of a URL or bare domain, without ``www.``."""
    if not url or len(url) > MAX_URL_LENGTH:
        return None
    try:
        host = urlsplit(url if "//" in url else f"//{url}").hostname
    except ValueError:
        return None
    return host.removeprefix("www.") if host else None


def _follow_moved_accounts(session: Session, link: Link, result: FetchResult) -> None:
    """Make sure that ``link`` has each account that moved to another connection id once, under the new id."""
    _move_accounts(session, link, result)
    _join_moved_copies(session, link, result)


def _move_accounts(session: Session, link: Link, result: FetchResult) -> None:
    """Give stored accounts the connection that ``result`` has them under, where that changed.

    Stored as new accounts, all their transactions would show and count twice. Usually none moved, and nothing is
    written.
    """
    moves = _moved_accounts(session, link.id, result)
    if not moves:
        return

    _lock_link(session, link)
    connections = _connections_by_key(session, link.id)
    already_there: dict[str, list[Account]] = {}
    for (connection_id, _), account in _accounts_by_key(session, link.id).items():
        already_there.setdefault(connection_id, []).append(account)
    shown = {new_id for old, _, new_id in moves if not old.hidden}
    # Shown accounts also move to these, which the user hid while they had no accounts.
    hidden_empty = {
        new_id
        for new_id in shown - already_there.keys()
        if (connection := connections.get(new_id)) is not None and connection.hidden
    }
    described = {row.id: row for row in result.connections}
    moving = {account.id for _, account, _ in moves}
    waiting = [  # Hidden connections with accounts that may move later, even if the result still names them.
        old
        for key, old in connections.items()
        if old.hidden
        and key == old.institution_id
        and any(not row.hidden and row.id not in moving for row in already_there.get(key, []))
    ]
    awaiting = {new_id for new_id in hidden_empty if any(_same_institution(old, described[new_id]) for old in waiting)}
    for old, account, new_id in moves:
        if (connection := connections.get(new_id)) is None:
            # The rest is filled in when the result is stored.
            connection = Connection(link_id=link.id, external_id=new_id, name=old.name)
            session.add(connection)
            connections[new_id] = connection
        if new_id in hidden_empty:
            # Showing it again must not show what a hidden connection had, even if that moves there later: by then,
            # nothing tells that a shown account joined. So if any may, hide the accounts that join instead. One that is
            # new to the link still shows then.
            connection.hidden = new_id not in awaiting
            if old.hidden or not connection.hidden:
                account.hidden = True
        elif new_id not in already_there:  # New, or stored without its accounts while their history was unavailable.
            connection.hidden = new_id not in shown  # Hidden only if all that moves there was.
        elif connection.hidden and new_id in shown:
            connection.hidden = False
            for other in already_there[new_id]:
                other.hidden = True
        session.flush()
        if old.hidden and not connection.hidden:
            account.hidden = True
        account.connection_id = connection.id
    session.flush()
    left = {connection_id for connection_id, _ in _accounts_by_key(session, link.id)}
    for external_id in {old.external_id for old, _, _ in moves} - left:
        session.delete(connections[external_id])
    session.flush()


def _join_moved_copies(session: Session, link: Link, result: FetchResult) -> None:
    """Join accounts that were stored again under a new connection id before ``result`` described that connection.

    It happens when a new link is merged into a revoked one before the provider describes a bank that moved. Until the
    description, nothing shows that both copies are at the same bank.
    Usually there are none, and nothing is written.
    """
    copies = _moved_copies(session, link.id, result)
    if not copies:
        return

    _lock_link(session, link)
    connections = _connections_by_key(session, link.id)
    accounts = _accounts_by_key(session, link.id)
    for old, row, new_id in copies:
        connection, copy = connections[new_id], accounts[new_id, row.external_id]
        # One may be hidden as a duplicate of the other, so what either showed must stay shown.
        if not (old.hidden or row.hidden) and (connection.hidden or copy.hidden):
            if connection.hidden:
                connection.hidden = False
                for (connection_id, _), other in accounts.items():
                    if connection_id == new_id:
                        other.hidden = True
            copy.hidden = False
        if row.balance_date > copy.balance_date:  # The server used the old id again for a while.
            copy.balance, copy.available_balance = row.balance, row.available_balance
            copy.balance_date = row.balance_date
        _join_transactions(session, row.id, copy.id)
        session.delete(row)
    session.flush()
    left = {connection_id for connection_id, _ in _accounts_by_key(session, link.id)}
    for external_id in {old.external_id for old, _, _ in copies} - left:
        session.delete(connections[external_id])
    session.flush()


def _moved_copies(session: Session, link_id: int, result: FetchResult) -> list[tuple[Connection, Account, str]]:
    """Stored accounts also stored under their connection's new id: (the old connection, the account, the new id).

    Only if ``result`` is the first to describe the new connection: two accounts stored while both connections were
    described are different ones. Their transactions must show that they are the same, even if the names match, since
    joining two different accounts can't be undone.
    """
    gone = _gone_stand_ins(session, link_id, result)
    if not gone:
        return []
    described = {row.id: row for row in result.connections}
    undescribed = {
        key
        for key, row in _connections_by_key(session, link_id).items()
        if key in described and row.name == key and row.institution_id is None and row.institution_url is None
    }
    if not undescribed:
        return []

    @cache  # Many accounts can share a pair of connections.
    def same_institution(old_id: str, new_id: str) -> bool:
        return _same_institution(gone[old_id], described[new_id])

    stored = _accounts_by_key(session, link_id)
    by_identity: dict[tuple[str, str], list[str]] = {}
    for (connection_id, account_id), row in stored.items():
        if connection_id in undescribed:
            by_identity.setdefault((account_id, row.currency), []).append(connection_id)
    candidates = [
        (old, row, new_id)
        for identity, rows in _by_identity(stored, gone).items()
        if max(len(rows), len(new_ids := by_identity.get(identity, []))) <= MAX_SAME_IDENTITY
        for (old, row), new_id in product(rows, new_ids)
        if same_institution(old.external_id, new_id)
    ]
    if not candidates:
        return []
    # What this sync fetched last, as it is newer and may be what shows that they are the same.
    keys = {stored[new_id, row.external_id].id: (new_id, row.external_id) for _, row, new_id in candidates}
    transactions = [*_posted_transactions(session, keys), *result.transactions]
    copies = _with_shared_transactions(session, candidates, replace(result, transactions=transactions))
    old_uses = Counter(row.id for _, row, _ in copies)
    new_uses = Counter((new_id, row.external_id) for _, row, new_id in copies)
    return [
        (old, row, new_id)
        for old, row, new_id in copies
        if old_uses[row.id] == 1 and new_uses[new_id, row.external_id] == 1
    ]


def _posted_transactions(session: Session, keys: Mapping[int, tuple[str, str]]) -> list[core.Transaction]:
    """The posted transactions of the accounts with these row ids, given with their external ids, to compare them.

    Only the columns that are compared are loaded, since there can be many.
    """
    columns = (Transaction.external_id, Transaction.amount, Transaction.posted_at)
    return [
        core.Transaction(
            id=external_id,
            connection_id=connection_id,
            account_id=account_id,
            amount=amount,
            description="",
            posted_at=posted_at,
        )
        for row_id, (connection_id, account_id) in keys.items()
        for external_id, amount, posted_at in session.execute(
            select(*columns).where(Transaction.account_id == row_id, Transaction.pending.is_(False))
        )
    ]


def _join_transactions(session: Session, old_id: int, new_id: int) -> None:
    """Give the account ``new_id`` the transactions that only ``old_id`` has.

    Those that both have keep the newer copy, but when they were first seen comes from the older one. One that is
    posted only in the old copy keeps that one: a pending one could be deleted as vanished.
    """
    _keep_first_seen(session, new_id, old_id)  # Before the newer copy of some is deleted.
    old, new = aliased(Transaction), aliased(Transaction)
    posted_in_old = select(old.external_id).where(old.account_id == old_id, old.pending.is_(False))
    session.execute(
        delete(Transaction)
        .where(
            Transaction.account_id == new_id,
            Transaction.pending.is_(True),
            Transaction.external_id.in_(posted_in_old),
        )
        .execution_options(synchronize_session=False)
    )
    _keep_first_seen(session, old_id, new_id)
    in_new = select(new.external_id).where(new.account_id == new_id)
    session.execute(
        update(Transaction)
        .where(Transaction.account_id == old_id, Transaction.external_id.not_in(in_new))
        .values(account_id=new_id)
        .execution_options(synchronize_session=False)
    )


def _keep_first_seen(session: Session, source_id: int, target_id: int) -> None:
    """Date the transactions of the account ``target_id`` that ``source_id`` has too by whichever was seen first."""
    source, target = aliased(Transaction), aliased(Transaction)
    seen_earlier = session.execute(
        select(target.id, target.posted_at, target.transacted_at, target.occurred_at, source.first_seen_at)
        .join(source, source.external_id == target.external_id)
        .where(
            source.account_id == source_id,
            target.account_id == target_id,
            source.first_seen_at < target.first_seen_at,
        )
    ).all()
    values = [
        {
            "id": row_id,
            "first_seen_at": first_seen_at,
            "occurred_at": first_seen_at if posted_at is None and transacted_at is None else occurred_at,
        }
        for row_id, posted_at, transacted_at, occurred_at, first_seen_at in seen_earlier
    ]
    for start in range(0, len(values), WRITE_BATCH):
        session.execute(update(Transaction), values[start : start + WRITE_BATCH])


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
        row.uncovered = False
        session.add(row)
        rows[(account.connection_id, account.id)] = row
    session.flush()
    return rows


@dataclass
class _TransactionChanges:
    """How the stored transactions differ from the fetched ones, by external (connection id, account id)."""

    seen: dict[tuple[str, str], set[str]] = field(default_factory=dict)
    """The external ids fetched."""
    added: dict[tuple[str, str], list[dict[str, Any]]] = field(default_factory=dict)
    """Column values of new rows, all but the account's row id."""
    updated: list[dict[str, Any]] = field(default_factory=list)
    """Row ids and column values of rows that changed."""


def _transaction_changes(
    session: Session,
    link: Link,
    result: FetchResult,
    now: datetime,
    first_seen: Mapping[tuple[str, str, str], datetime],
) -> _TransactionChanges:
    """Compares the fetched transactions with the stored ones, without writing anything."""
    fetched: dict[tuple[str, str], dict[str, core.Transaction]] = {
        (account.connection_id, account.id): {} for account in result.accounts
    }
    for transaction in result.transactions:
        # Transactions of an account the provider did not describe are skipped.
        if (of_account := fetched.get((transaction.connection_id, transaction.account_id))) is not None:
            of_account[transaction.id] = transaction  # The last copy of a repeated one wins.

    account_ids = {
        (connection_id, account_id): row_id
        for connection_id, account_id, row_id in session.execute(
            select(Connection.external_id, Account.external_id, Account.id)
            .join(Account, Account.connection_id == Connection.id)
            .where(Connection.link_id == link.id)
        )
    }
    changes = _TransactionChanges()
    for key, transactions in fetched.items():
        changes.seen[key] = set(transactions)
        stored: set[str] = set()
        ids = list(transactions) if key in account_ids else []
        for start in range(0, len(ids), LOOKUP_BATCH):
            # Only the rows being refreshed are loaded, not the account's whole history.
            for row in session.scalars(
                select(Transaction).where(
                    Transaction.account_id == account_ids[key],
                    Transaction.external_id.in_(ids[start : start + LOOKUP_BATCH]),
                )
            ):
                stored.add(row.external_id)
                values = _transaction_values(transactions[row.external_id], row.first_seen_at)
                if any(getattr(row, column) != value for column, value in values.items()):
                    changes.updated.append({"id": row.id, **values})
        changes.added[key] = [
            {"external_id": external_id, "first_seen_at": seen_at, **_transaction_values(transaction, seen_at)}
            for external_id, transaction in transactions.items()
            if external_id not in stored
            for seen_at in [first_seen.get((*key, external_id), now)]
        ]
    return changes


def _transaction_values(transaction: core.Transaction, first_seen_at: datetime) -> dict[str, Any]:
    """The columns that every sync refreshes."""
    return {
        "amount": transaction.amount,
        "description": transaction.description,
        "payee": transaction.payee,
        "memo": transaction.memo,
        "pending": transaction.pending,
        "posted_at": transaction.posted_at,
        "transacted_at": transaction.transacted_at,
        "occurred_at": transaction.occurred_at or first_seen_at,
        "extra": dict(transaction.extra),
    }


def _upsert_transactions(
    session: Session, accounts: dict[tuple[str, str], Account], changes: _TransactionChanges
) -> dict[int, set[str]]:
    """Returns the external ids fetched, keyed by account row id."""
    # Bulk statements: writing this many rows through ORM objects would hold the write lock several times longer.
    # In batches, to keep memory use and pauses of the event loop down.
    added = [{"account_id": accounts[key].id, **values} for key, rows in changes.added.items() for values in rows]
    for start in range(0, len(added), WRITE_BATCH):
        session.execute(insert(Transaction), added[start : start + WRITE_BATCH])
    for start in range(0, len(changes.updated), WRITE_BATCH):
        session.execute(update(Transaction), changes.updated[start : start + WRITE_BATCH])
    return {accounts[key].id: external_ids for key, external_ids in changes.seen.items()}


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
