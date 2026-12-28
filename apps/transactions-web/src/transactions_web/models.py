"""Database tables.

Data mirrors the provider-neutral models in ``transactions_core``, scoped to the
link it was fetched through::

    User ─< Link ─< Connection ─< Account ─< Transaction

``external_id`` columns hold the provider's identifier, which is only unique
within the parent row.

``hidden`` on a link, connection or account hides it and everything below it
from the dashboard, without changing the children's own setting.
"""

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import ForeignKey, Index, UniqueConstraint, false, true
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, utcnow


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(unique=True)
    password_hash: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    session_version: Mapped[int] = mapped_column(default=0, server_default="0")
    """Stored in each session at login; bumping it signs out all of the user's sessions."""

    # Dashboard preferences; see transactions_web.preferences.
    show_money_in: Mapped[bool] = mapped_column(default=True, server_default=true())
    show_pending: Mapped[bool] = mapped_column(default=True, server_default=true())


class Link(Base):
    """A set of provider credentials a user connected, such as one SimpleFIN access URL."""

    __tablename__ = "links"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    provider: Mapped[str]
    """Registry name of the provider, e.g. ``simplefin``."""
    encrypted_credentials: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    last_sync_attempt_at: Mapped[datetime | None]
    last_synced_at: Mapped[datetime | None]
    """When data was last fetched successfully."""
    last_sync_error: Mapped[str | None]
    """Why the last attempt fetched nothing; cleared on success."""
    sync_issues: Mapped[list[str]] = mapped_column(default=list)
    """Partial problems the provider reported on the last successful sync."""
    history_incomplete: Mapped[bool] = mapped_column(default=False, server_default=false())
    """Whether a bank or account had a problem, so its transactions may arrive late, and no sync has looked back
    further since; one does within about a day."""
    history_retried_at: Mapped[datetime | None]
    """When a sync last looked back further for ``history_incomplete``, whether or not that worked."""
    hidden: Mapped[bool] = mapped_column(default=False, server_default=false())
    """Hide everything from this link on the dashboard. It keeps syncing."""


class Connection(Base):
    """A login at one institution, reached through a link."""

    __tablename__ = "connections"
    __table_args__ = (UniqueConstraint("link_id", "external_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    link_id: Mapped[int] = mapped_column(ForeignKey("links.id", ondelete="CASCADE"))
    external_id: Mapped[str]
    name: Mapped[str]
    institution_id: Mapped[str | None]
    institution_url: Mapped[str | None]
    hidden: Mapped[bool] = mapped_column(default=False, server_default=false())
    """Hide this connection's accounts on the dashboard. It keeps syncing."""


class Account(Base):
    __tablename__ = "accounts"
    __table_args__ = (UniqueConstraint("connection_id", "external_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    connection_id: Mapped[int] = mapped_column(ForeignKey("connections.id", ondelete="CASCADE"))
    external_id: Mapped[str]
    name: Mapped[str]
    currency: Mapped[str]
    balance: Mapped[Decimal]
    available_balance: Mapped[Decimal | None]
    balance_date: Mapped[datetime]
    extra: Mapped[dict[str, Any]] = mapped_column(default=dict)
    hidden: Mapped[bool] = mapped_column(default=False, server_default=false())
    """Hide this account's transactions on the dashboard. It keeps syncing."""
    uncovered: Mapped[bool] = mapped_column(default=False, server_default=false())
    """Whether the link was reconnected with credentials that have not returned this account yet. If they do, it gets
    its first history again, like a new account, as it may have missed transactions since."""
    behind_since: Mapped[datetime | None]
    """The last sync before those that didn't return this account, or reported a problem that may have kept
    transactions from it. ``None`` if the link's last sync updated it. If its first history could not be read, early
    enough for all of that to count as missed."""
    unreadable_since: Mapped[datetime | None]
    """When fetching the history it missed first returned none that could be read, though recent transactions could be.
    ``None`` once a sync updates it."""
    last_updated_at: Mapped[datetime | None]
    """If ``behind_since`` is earlier than that: the last sync that got its recent transactions, though not what it
    missed before, or else the one that first stored it."""


class Transaction(Base):
    __tablename__ = "transactions"
    __table_args__ = (
        UniqueConstraint("account_id", "external_id"),
        Index("ix_transactions_occurred_at_id", "occurred_at", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"))
    external_id: Mapped[str]
    amount: Mapped[Decimal]
    description: Mapped[str]
    payee: Mapped[str | None]
    memo: Mapped[str | None]
    pending: Mapped[bool]
    posted_at: Mapped[datetime | None]
    transacted_at: Mapped[datetime | None]
    occurred_at: Mapped[datetime]
    """Sort key: when it happened if known, else when it posted, else when first seen."""
    first_seen_at: Mapped[datetime] = mapped_column(default=utcnow)
    extra: Mapped[dict[str, Any]] = mapped_column(default=dict)

    @property
    def display_name(self) -> str:
        return self.payee or self.description
