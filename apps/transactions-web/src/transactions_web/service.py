import asyncio
import httpx
from datetime import UTC, datetime, timedelta
from sqlmodel import Session, select
from transactions_core import FetchResult, ProviderError, SimpleFinProvider
from .db import Connection, CachedAccount, CachedTransaction
from .config import settings


async def add_connection(session: Session, user_id: int, token: str):
    """Exchanges token using Core and saves encrypted URL to DB."""
    # 1. Exchange token for real URL
    async with httpx.AsyncClient(timeout=30.0) as client:
        credentials = await SimpleFinProvider.connect(token, client)

    # 2. Encrypt URL before storage
    encrypted_url = settings.encryptor.encrypt(credentials["access_url"])

    conn = Connection(user_id=user_id, access_url=encrypted_url)
    session.add(conn)
    session.commit()

    # 3. Trigger an immediate initial sync so the user sees data
    await sync_data(session, user_id)


async def get_dashboard_data(session: Session, user_id: int):
    """
    READ-ONLY: Fetches transactions from the local database cache.
    Returns (List[CachedTransaction], List[str] errors).
    """
    # Join Connection to filter by user_id
    statement = (
        select(CachedTransaction)
        .join(Connection)
        .where(Connection.user_id == user_id)
        .order_by(CachedTransaction.date.desc())
    )
    transactions = session.exec(statement).all()

    # Check if we have any connections that have never been synced
    connections = session.exec(
        select(Connection).where(Connection.user_id == user_id)
    ).all()
    errors = []

    # Simple check to warn if data might be stale (optional logic)
    if connections and not transactions:
        # If we have connections but no data, it's likely a sync hasn't finished yet
        pass

    return transactions, errors


async def get_accounts(session: Session, user_id: int):
    """
    READ-ONLY: Fetches accounts from the local database cache.
    """
    statement = (
        select(CachedAccount).join(Connection).where(Connection.user_id == user_id)
    )
    accounts = session.exec(statement).all()

    # Convert to dictionary format expected by template
    return [
        {
            "name": acc.name,
            "balance": acc.balance,
            "currency": acc.currency,
            "org": acc.org_name,
            "error": False,
        }
        for acc in accounts
    ]


async def _fetch(conn: Connection, client: httpx.AsyncClient) -> FetchResult:
    credentials = {"access_url": settings.encryptor.decrypt(conn.access_url)}
    start = datetime.now(UTC) - timedelta(days=60)
    return await SimpleFinProvider(credentials, client).fetch(start)


async def sync_data(session: Session, user_id: int):
    """
    WRITE: Fetches fresh data (Txns AND Accounts), wipes old cache, inserts new.
    """
    connections = session.exec(
        select(Connection).where(Connection.user_id == user_id)
    ).all()

    all_errors = []

    if connections:
        async with httpx.AsyncClient(timeout=30.0) as client:
            # Wait for all connections
            results = await asyncio.gather(
                *(_fetch(conn, client) for conn in connections), return_exceptions=True
            )

        for conn, result in zip(connections, results):
            if isinstance(result, ProviderError):
                all_errors.append(str(result))
                continue
            if isinstance(result, BaseException):
                all_errors.append(f"Unexpected error syncing connection {conn.id}")
                continue

            all_errors.extend(issue.message for issue in result.issues)
            connection_names = {c.id: c.name for c in result.connections}
            accounts = {(a.connection_id, a.id): a for a in result.accounts}

            # --- DATABASE WIPE & REPLACE ---
            try:
                conn.last_synced_at = datetime.now()
                session.add(conn)

                # 1. Wipe Old Data
                for t in session.exec(
                    select(CachedTransaction).where(
                        CachedTransaction.connection_id == conn.id
                    )
                ).all():
                    session.delete(t)

                for a in session.exec(
                    select(CachedAccount).where(
                        CachedAccount.connection_id == conn.id
                    )
                ).all():
                    session.delete(a)

                # 2. Insert New Transactions
                for t in result.transactions:
                    account = accounts[(t.connection_id, t.account_id)]
                    session.add(
                        CachedTransaction(
                            connection_id=conn.id,
                            external_id=t.id,
                            date=t.occurred_at or datetime.now(UTC),
                            amount=t.amount,
                            payee=t.payee or t.description,
                            description=t.description,
                            account_name=account.name,
                            org_name=connection_names.get(account.connection_id, ""),
                        )
                    )

                # 3. Insert New Accounts
                for a in result.accounts:
                    session.add(
                        CachedAccount(
                            connection_id=conn.id,
                            external_id=a.id,
                            name=a.name,
                            org_name=connection_names.get(a.connection_id, ""),
                            currency=a.currency,
                            balance=a.balance,
                        )
                    )

                session.commit()
            except Exception:
                session.rollback()
                all_errors.append(f"Could not save data for connection {conn.id}")

    txns, error = await get_dashboard_data(session, user_id)
    if error:
        all_errors.append(error)

    return txns, list(dict.fromkeys(all_errors))
