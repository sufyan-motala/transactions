from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from .. import queries
from ..auth import CsrfProtected, CurrentUser
from ..dependencies import AppSettings, DbSession, Sync
from ..models import Transaction
from ..templating import group_by_month, month_label, render

router = APIRouter()


@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request, user: CurrentUser, session: DbSession, settings: AppSettings):
    return render(
        request,
        "dashboard.html",
        {
            "sync_status": queries.sync_status(session, user.id),
            **_transaction_list(session, user.id, settings.timezone),
        },
    )


@router.get("/transactions", response_class=HTMLResponse)
def more_transactions(request: Request, before: int, user: CurrentUser, session: DbSession, settings: AppSettings):
    """The page of transactions after ``before``, appended by infinite scroll."""
    return render(
        request,
        "partials/transaction_list.html",
        _transaction_list(session, user.id, settings.timezone, before),
    )


@router.post("/sync", response_class=HTMLResponse, dependencies=[CsrfProtected])
async def sync(request: Request, user: CurrentUser, session: DbSession, settings: AppSettings, sync: Sync):
    synced = await sync.sync_user(user.id)
    # The sync committed in its own session; don't read stale state from this one.
    session.expire_all()
    sync_status = queries.sync_status(session, user.id)

    if synced:
        notices, notice_tone = sync_status.problems, "error"
    else:
        cooldown_minutes = int(settings.sync_cooldown.total_seconds() // 60)
        notices, notice_tone = [f"Already synced in the last {cooldown_minutes} minutes."], "info"
    return render(
        request,
        "partials/sync_result.html",
        {
            "sync_status": sync_status,
            "notices": notices,
            "notice_tone": notice_tone,
            **_transaction_list(session, user.id, settings.timezone),
        },
    )


def _transaction_list(session: Session, user_id: int, timezone: ZoneInfo, before: int | None = None) -> dict[str, Any]:
    """Context for ``partials/transaction_list.html``."""
    page = queries.transaction_page(session, user_id, before)
    cursor = session.get(Transaction, before) if before is not None else None
    return {
        "months": group_by_month(page.rows, timezone),
        "next_cursor": page.next_cursor,
        "is_first_page": before is None,
        "has_links": bool(queries.links(session, user_id)),
        # Lets a continued page skip repeating the month header it starts in.
        "previous_month": month_label(cursor.occurred_at, timezone) if cursor else None,
    }
