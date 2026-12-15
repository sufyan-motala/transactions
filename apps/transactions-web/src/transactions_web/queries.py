"""Read-only queries backing the pages. Every query is scoped to a single user."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import Float, Select, and_, cast, or_, select
from sqlalchemy.orm import Session

from transactions_core import PROVIDERS

from .models import Account, Connection, Link, Transaction, User
from .months import month_label

PAGE_SIZE = 50

_visible = (Link.hidden.is_(False), Connection.hidden.is_(False), Account.hidden.is_(False))
"""Shown on the dashboard: hiding a link or connection hides everything below it."""

# Amounts are stored as exact decimal text, which SQL cannot sum reliably. SQL only
# tests the sign (exact even through a float cast); sums are done in Python.
_money_out = cast(Transaction.amount, Float) < 0
_not_money_in = cast(Transaction.amount, Float) <= 0

type Totals = dict[str, Decimal]
"""Amounts by currency. Kept apart because different currencies cannot be added."""


@dataclass(frozen=True)
class TransactionRow:
    transaction: Transaction
    account: Account
    connection: Connection


@dataclass(frozen=True)
class Cursor:
    """The sort key of the last row already shown; the next page starts after it.

    Carried by value rather than looked up by id, so paging still continues after a
    sync deletes or re-dates that row, as it does when a pending transaction posts.
    """

    occurred_at: datetime
    id: int


@dataclass(frozen=True)
class TransactionPage:
    rows: list[TransactionRow]
    next_cursor: Cursor | None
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


def transaction_page(session: Session, user: User, before: Cursor | None = None) -> TransactionPage:
    """The user's visible transactions, filtered by their preferences, newest first after ``before``."""
    statement = (
        _visible_transactions(select(Transaction, Account, Connection), user.id, walk_by_date=True)
        .order_by(Transaction.occurred_at.desc(), Transaction.id.desc())
        .limit(PAGE_SIZE + 1)
    )
    if not user.show_pending:
        statement = statement.where(Transaction.pending.is_(False))
    if not user.show_money_in:
        statement = statement.where(_not_money_in)
    if before is not None:
        statement = statement.where(
            or_(
                Transaction.occurred_at < before.occurred_at,
                and_(Transaction.occurred_at == before.occurred_at, Transaction.id < before.id),
            )
        )

    rows = [TransactionRow(*row) for row in session.execute(statement)]
    has_more = len(rows) > PAGE_SIZE
    rows = rows[:PAGE_SIZE]
    last = rows[-1].transaction if has_more else None
    return TransactionPage(rows=rows, next_cursor=Cursor(last.occurred_at, last.id) if last else None)


def spent_by_month(
    session: Session, user_id: int, start: datetime, end: datetime, timezone: ZoneInfo
) -> dict[str, Totals]:
    """Money out of visible accounts in ``[start, end)``, by month label then currency.

    Only posted transactions count. Spending is shown as a positive amount.
    """
    statement = _visible_transactions(select(Transaction.occurred_at, Transaction.amount, Account.currency), user_id)
    rows = session.execute(
        statement.where(
            Transaction.pending.is_(False),
            _money_out,
            Transaction.occurred_at >= start,
            Transaction.occurred_at < end,
        )
    )

    totals: defaultdict[str, defaultdict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    for occurred_at, amount, currency in rows:
        totals[month_label(occurred_at, timezone)][currency] -= amount
    return {month: dict(by_currency) for month, by_currency in totals.items()}


def _visible_transactions[*Ts](statement: Select[*Ts], user_id: int, walk_by_date: bool = False) -> Select[*Ts]:
    """Restrict a select over transactions to the user's visible accounts.

    ``walk_by_date`` is for a newest-first, limited query: it keeps SQLite from looking
    transactions up by account, which would sort all of the user's history before the limit
    applies. Walking the date index instead stops after one page. Adding zero keeps the
    account index out of the join without changing which rows match.
    """
    account_id = Transaction.account_id + 0 if walk_by_date else Transaction.account_id
    return (
        statement.join(Account, account_id == Account.id)
        .join(Connection, Account.connection_id == Connection.id)
        .join(Link, Connection.link_id == Link.id)
        .where(Link.user_id == user_id, *_visible)
    )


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


def owned_transaction(session: Session, user_id: int, transaction_id: int) -> Transaction | None:
    return session.scalar(
        select(Transaction)
        .join(Account)
        .join(Connection)
        .join(Link)
        .where(Transaction.id == transaction_id, Link.user_id == user_id)
    )
