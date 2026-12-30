from datetime import UTC, datetime, timedelta
from math import ceil
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from .. import queries
from ..auth import CsrfProtected, CurrentUser
from ..db import utcnow
from ..dependencies import AppSettings, DbSession, RowId, Sync, UrlDatetime
from ..models import User
from ..months import month_bounds, month_label
from ..templating import group_by_month, render

router = APIRouter()


@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request, user: CurrentUser, session: DbSession, settings: AppSettings):
    transaction_list = _transaction_list(session, user, settings.timezone)
    return render(
        request,
        "dashboard.html",
        {
            "sync_status": queries.sync_status(session, user.id),
            **_month_summary(session, user.id, settings.timezone, transaction_list["month_totals"]),
            **transaction_list,
        },
    )


@router.get("/transactions", response_class=HTMLResponse)
def more_transactions(
    request: Request,
    before: RowId,
    user: CurrentUser,
    session: DbSession,
    settings: AppSettings,
    at: UrlDatetime | None = None,
):
    """The page of transactions after the cursor ``(at, before)``, appended by infinite scroll."""
    if at is not None:
        cursor = queries.Cursor(at, before)
    else:
        # Links rendered before the cursor carried its time. Only the user's own
        # transaction can be a cursor; another user's would leak its date.
        row = queries.owned_transaction(session, user.id, before)
        cursor = queries.Cursor(row.occurred_at, row.id) if row else None
    return render(
        request,
        "partials/transaction_list.html",
        _transaction_list(session, user, settings.timezone, cursor, continuing=True),
    )


@router.post("/sync", response_class=HTMLResponse, dependencies=[CsrfProtected])
async def sync(request: Request, user: CurrentUser, session: DbSession, settings: AppSettings, sync: Sync):
    synced = await sync.sync_user(user.id)
    # The sync committed in its own session; don't read stale state from this one.
    session.expire_all()
    sync_status = queries.sync_status(session, user.id)

    if synced:
        notices, notice_tone = sync_status.problems, "error"
    elif not sync_status.has_links:
        # The page predates the last connection being removed.
        notices, notice_tone = ["There are no connections to sync."], "info"
    else:
        # A failed attempt counts towards the cooldown too, so the data may not be up to date.
        if failed := [link for link in queries.links(session, user.id) if link.last_sync_error]:
            errors = dict.fromkeys(link.last_sync_error for link in failed)
            attempts = [link.last_sync_attempt_at for link in failed if link.last_sync_attempt_at]
            last_attempt = min(attempts, default=utcnow())
            minutes_left = max(1, ceil((last_attempt + settings.sync_cooldown - utcnow()) / timedelta(minutes=1)))
            unit = "minute" if minutes_left == 1 else "minutes"
            notices, notice_tone = [*errors, f"You can try again in {minutes_left} {unit}."], "error"
        else:
            cooldown_minutes = int(settings.sync_cooldown.total_seconds() // 60)
            notices, notice_tone = [f"Already synced in the last {cooldown_minutes} minutes."], "info"
    transaction_list = _transaction_list(session, user, settings.timezone)
    return render(
        request,
        "partials/sync_result.html",
        {
            "sync_status": sync_status,
            "notices": notices,
            "notice_tone": notice_tone,
            **_month_summary(session, user.id, settings.timezone, transaction_list["month_totals"]),
            **transaction_list,
        },
    )


def _month_summary(
    session: Session, user_id: int, timezone: ZoneInfo, known_totals: dict[str, queries.Totals] | None = None
) -> dict[str, Any]:
    """Context for ``partials/month_summary.html``: spending so far this month.

    ``known_totals`` are whole-month totals already computed for the page, which spare a second
    pass over this month's transactions when they include it.
    """
    now = datetime.now(UTC)
    current_month = month_label(now, timezone)
    if known_totals is not None and current_month in known_totals:
        return {"current_month": current_month, "current_month_spent": known_totals[current_month]}
    spent = queries.spent_by_month(session, user_id, *month_bounds(now, timezone), timezone)
    return {"current_month": current_month, "current_month_spent": spent.get(current_month, {})}


def _transaction_list(
    session: Session, user: User, timezone: ZoneInfo, before: queries.Cursor | None = None, continuing: bool = False
) -> dict[str, Any]:
    """Context for ``partials/transaction_list.html``.

    ``continuing`` pages follow ``before``, and are empty without it.
    """
    if continuing and before is None:
        page = queries.TransactionPage(rows=[], next_cursor=None)
    else:
        page = queries.transaction_page(session, user, before)
    month_totals = {}
    if page.rows:
        # Totals cover each whole month on the page, not just the rows loaded so far.
        start, _ = month_bounds(page.rows[-1].transaction.occurred_at, timezone)
        _, end = month_bounds(page.rows[0].transaction.occurred_at, timezone)
        month_totals = queries.spent_by_month(session, user.id, start, end, timezone)
    return {
        "months": group_by_month(page.rows, timezone),
        "month_totals": month_totals,
        "next_cursor": page.next_cursor,
        "is_first_page": not continuing,
        "has_links": bool(queries.links(session, user.id)),
        # Lets a continued page skip repeating the month header it starts in.
        "previous_month": month_label(before.occurred_at, timezone) if before else None,
    }
