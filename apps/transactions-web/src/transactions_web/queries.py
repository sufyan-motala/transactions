"""Read-only queries backing the pages. Every query is scoped to a single user."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from transactions_core import PROVIDERS

from .models import Account, Connection, Link, Transaction

PAGE_SIZE = 50

_visible = (Link.hidden.is_(False), Connection.hidden.is_(False), Account.hidden.is_(False))
"""Shown on the dashboard: hiding a link or connection hides everything below it."""


@dataclass(frozen=True)
class TransactionRow:
    transaction: Transaction
    account: Account
    connection: Connection


@dataclass(frozen=True)
class TransactionPage:
    rows: list[TransactionRow]
    next_cursor: int | None
    """Pass as ``before`` to fetch the following page; ``None`` on the last page."""


@dataclass(frozen=True)
class ConnectionSummary:
    connection: Connection
    accounts: list[Account]


@dataclass(frozen=True)
class LinkSummary:
    link: Link
    connections: list[ConnectionSummary]

    @property
    def provider_name(self) -> str:
        provider = PROVIDERS.get(self.link.provider)
        return provider.display_name if provider else self.link.provider


@dataclass(frozen=True)
class SyncStatus:
    has_links: bool
    last_synced_at: datetime | None
    problems: list[str]


def transaction_page(session: Session, user_id: int, before: int | None = None) -> TransactionPage:
    """Newest first, starting after the transaction with id ``before``."""
    statement = (
        select(Transaction, Account, Connection)
        .join(Account, Transaction.account_id == Account.id)
        .join(Connection, Account.connection_id == Connection.id)
        .join(Link, Connection.link_id == Link.id)
        .where(Link.user_id == user_id, *_visible)
        .order_by(Transaction.occurred_at.desc(), Transaction.id.desc())
        .limit(PAGE_SIZE + 1)
    )
    if before is not None:
        cursor = session.get(Transaction, before)
        if cursor is None:
            return TransactionPage(rows=[], next_cursor=None)
        statement = statement.where(
            or_(
                Transaction.occurred_at < cursor.occurred_at,
                and_(Transaction.occurred_at == cursor.occurred_at, Transaction.id < cursor.id),
            )
        )

    rows = [TransactionRow(*row) for row in session.execute(statement)]
    has_more = len(rows) > PAGE_SIZE
    rows = rows[:PAGE_SIZE]
    return TransactionPage(rows=rows, next_cursor=rows[-1].transaction.id if has_more else None)


def links(session: Session, user_id: int) -> list[Link]:
    return list(session.scalars(select(Link).where(Link.user_id == user_id).order_by(Link.created_at)))


def link_summaries(session: Session, user_id: int, link_id: int | None = None) -> list[LinkSummary]:
    """Each of the user's links with its connections and accounts; only ``link_id`` if given."""
    user_links = [link for link in links(session, user_id) if link_id is None or link.id == link_id]
    link_ids = [link.id for link in user_links]
    connections = session.scalars(
        select(Connection).where(Connection.link_id.in_(link_ids)).order_by(Connection.name, Connection.id)
    ).all()
    accounts = session.scalars(
        select(Account)
        .where(Account.connection_id.in_([connection.id for connection in connections]))
        .order_by(Account.name, Account.id)
    ).all()

    accounts_by_connection: defaultdict[int, list[Account]] = defaultdict(list)
    for account in accounts:
        accounts_by_connection[account.connection_id].append(account)
    connections_by_link: defaultdict[int, list[ConnectionSummary]] = defaultdict(list)
    for connection in connections:
        connections_by_link[connection.link_id].append(
            ConnectionSummary(connection=connection, accounts=accounts_by_connection[connection.id])
        )
    return [LinkSummary(link=link, connections=connections_by_link[link.id]) for link in user_links]


def sync_status(session: Session, user_id: int) -> SyncStatus:
    user_links = links(session, user_id)
    synced_times = [link.last_synced_at for link in user_links if link.last_synced_at]
    return SyncStatus(
        has_links=bool(user_links),
        last_synced_at=max(synced_times, default=None),
        problems=[link.last_sync_error for link in user_links if link.last_sync_error]
        + [issue for link in user_links for issue in link.sync_issues],
    )


def owned_link(session: Session, user_id: int, link_id: int) -> Link | None:
    return session.scalar(select(Link).where(Link.id == link_id, Link.user_id == user_id))


def owned_connection(session: Session, user_id: int, connection_id: int) -> Connection | None:
    return session.scalar(select(Connection).join(Link).where(Connection.id == connection_id, Link.user_id == user_id))


def owned_account(session: Session, user_id: int, account_id: int) -> Account | None:
    return session.scalar(
        select(Account).join(Connection).join(Link).where(Account.id == account_id, Link.user_id == user_id)
    )
