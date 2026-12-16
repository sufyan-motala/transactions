"""Pins query shapes that keep pages and syncs fast as history grows."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from transactions_web import queries
from transactions_web.models import Account, Connection, Link, Transaction, User
from transactions_web.routes import dashboard as dashboard_module
from transactions_web.sync import LOOKUP_BATCH, store_result

NOW = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)


def _seed(engine, user_id: int, count: int) -> None:
    with Session(engine) as session:
        link = Link(user_id=user_id, provider="fake", encrypted_credentials="x")
        session.add(link)
        session.flush()
        connection = Connection(link_id=link.id, external_id="CON-1", name="Big Bank")
        session.add(connection)
        session.flush()
        accounts = [
            Account(
                connection_id=connection.id,
                external_id=f"ACT-{n + 1}",
                name=f"Account {n}",
                currency="CAD",
                balance=Decimal(0),
                balance_date=NOW,
            )
            for n in range(3)
        ]
        session.add_all(accounts)
        session.flush()
        session.add_all(
            Transaction(
                account_id=accounts[n % 3].id,
                external_id=f"T{n}",
                amount=Decimal("-1.50"),
                description=f"Purchase {n}",
                pending=False,
                occurred_at=NOW - timedelta(hours=n),
            )
            for n in range(count)
        )
        session.commit()


def test_transaction_page_walks_the_date_index_without_sorting(engine, user_id):
    _seed(engine, user_id, 30)
    statements: list[tuple[str, tuple]] = []

    @event.listens_for(engine, "before_cursor_execute")
    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append((statement, parameters))

    with Session(engine) as session:
        queries.transaction_page(session, session.scalars(select(User)).one())
    event.remove(engine, "before_cursor_execute", capture)

    [(statement, parameters)] = [s for s in statements if "FROM transactions" in s[0]]
    with engine.connect() as connection:
        plan = " | ".join(row[3] for row in connection.exec_driver_sql(f"EXPLAIN QUERY PLAN {statement}", parameters))
    assert "TEMP B-TREE" not in plan, plan
    assert "SCAN transactions USING INDEX ix_transactions_occurred_at_id" in plan, plan


def test_transaction_page_pages_through_all_rows(engine, user_id):
    _seed(engine, user_id, queries.PAGE_SIZE * 2 + 5)
    with Session(engine) as session:
        user = session.scalars(select(User)).one()
        seen, cursor = [], None
        while True:
            page = queries.transaction_page(session, user, cursor)
            seen += [row.transaction.external_id for row in page.rows]
            if page.next_cursor is None:
                break
            cursor = page.next_cursor
    assert seen == [f"T{n}" for n in range(queries.PAGE_SIZE * 2 + 5)]


def test_later_pages_use_the_date_index_without_sorting(engine, user_id):
    """An OR of two comparisons made SQLite union two index scans and sort them (155ms at 50k rows)."""
    _seed(engine, user_id, 30)
    statements: list[tuple[str, tuple]] = []

    @event.listens_for(engine, "before_cursor_execute")
    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append((statement, parameters))

    with Session(engine) as session:
        queries.transaction_page(session, session.scalars(select(User)).one(), queries.Cursor(NOW, 10))
    event.remove(engine, "before_cursor_execute", capture)

    [(statement, parameters)] = [s for s in statements if "FROM transactions" in s[0]]
    with engine.connect() as connection:
        plan = " | ".join(row[3] for row in connection.exec_driver_sql(f"EXPLAIN QUERY PLAN {statement}", parameters))
    assert "TEMP B-TREE" not in plan, plan
    # The planner only picks the bad plan on large tables, so also pin the statement's shape.
    assert " OR " not in statement, statement


def test_paging_breaks_ties_in_occurred_at_by_id(engine, user_id):
    _seed(engine, user_id, queries.PAGE_SIZE + 10)
    with Session(engine) as session:
        for transaction in session.scalars(select(Transaction)):
            transaction.occurred_at = NOW
        session.commit()
        user = session.scalars(select(User)).one()
        first = queries.transaction_page(session, user)
        second = queries.transaction_page(session, user, first.next_cursor)
    ids = [row.transaction.id for row in first.rows + second.rows]
    assert ids == sorted(ids, reverse=True)
    assert len(set(ids)) == queries.PAGE_SIZE + 10


def test_dashboard_totals_the_current_month_once(client, register, monkeypatch, engine):
    register()
    with Session(engine) as session:
        registered_id = session.scalars(select(User.id)).one()
    _seed_current(engine, registered_id)
    calls = []
    original = queries.spent_by_month
    monkeypatch.setattr(dashboard_module.queries, "spent_by_month", lambda *a: calls.append(a) or original(*a))

    response = client.get("/")

    assert response.status_code == 200
    assert len(calls) == 1


def _seed_current(engine, user_id: int) -> None:
    _seed(engine, user_id, 3)
    with Session(engine) as session:
        now = datetime.now(UTC)
        for transaction in session.scalars(select(Transaction)):
            transaction.occurred_at = now
        session.commit()


def test_store_result_loads_only_the_fetched_transactions(engine, user_id, make_result, make_transaction):
    _seed(engine, user_id, 100)
    fetched = [make_transaction(f"T{n}", NOW, amount="-2.00") for n in range(0, 100, 6)]
    result = make_result(fetched)

    loaded: list[Transaction] = []

    def count_load(target: Transaction, context) -> None:
        loaded.append(target)

    event.listen(Transaction, "load", count_load)
    try:
        with Session(engine) as session:
            link = session.scalars(select(Link)).one()
            store_result(session, link, result, NOW)
            session.commit()
    finally:
        event.remove(Transaction, "load", count_load)

    with Session(engine) as session:
        amounts = {t.external_id: t.amount for t in session.scalars(select(Transaction))}

    assert len(loaded) == len(fetched)
    assert all(amounts[f"T{n}"] == Decimal("-2.00") for n in range(0, 100, 6))
    assert amounts["T1"] == Decimal("-1.50")
    assert amounts["T3"] == Decimal("-1.50")  # same account, not fetched: left alone


@pytest.mark.parametrize("extra", [0, 1])
def test_store_result_updates_in_batches(engine, user_id, make_result, make_transaction, extra):
    count = LOOKUP_BATCH * 2 + extra
    _seed(engine, user_id, 0)
    with Session(engine) as session:
        account = session.scalars(select(Account).where(Account.external_id == "ACT-1")).one()
        session.add_all(
            Transaction(
                account_id=account.id,
                external_id=f"T{n}",
                amount=Decimal("-1.00"),
                description="old",
                pending=False,
                occurred_at=NOW,
            )
            for n in range(count)
        )
        session.commit()
    fetched = [make_transaction(f"T{n}", NOW, amount="-2.00") for n in range(count)]
    result = make_result(fetched)

    with Session(engine) as session:
        store_result(session, session.scalars(select(Link)).one(), result, NOW)
        session.commit()
        rows = session.scalars(select(Transaction)).all()

    assert len(rows) == count
    assert {row.amount for row in rows} == {Decimal("-2.00")}
