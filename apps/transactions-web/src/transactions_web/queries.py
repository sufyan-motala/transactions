"""Read-only queries backing the pages. Every query is scoped to a single user."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from transactions_core import PROVIDERS

from .models import Account, Connection, Link, Transaction

PAGE_SIZE = 50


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
class LinkSummary:
    link: Link
    accounts: list[tuple[Account, Connection]]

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
        .where(Link.user_id == user_id)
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


def link_summaries(session: Session, user_id: int) -> list[LinkSummary]:
    user_links = links(session, user_id)
    accounts = session.execute(
        select(Account, Connection)
        .join(Connection, Account.connection_id == Connection.id)
        .where(Connection.link_id.in_([link.id for link in user_links]))
        .order_by(Connection.name, Account.name)
    )

    accounts_by_link: defaultdict[int, list[tuple[Account, Connection]]] = defaultdict(list)
    for account, connection in accounts:
        accounts_by_link[connection.link_id].append((account, connection))
    return [LinkSummary(link=link, accounts=accounts_by_link[link.id]) for link in user_links]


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
