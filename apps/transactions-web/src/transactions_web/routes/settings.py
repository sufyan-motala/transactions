from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from .. import queries
from ..auth import CsrfProtected, CurrentUser
from ..dependencies import AppSettings, DbSession, RowId
from ..models import Connection
from ..preferences import PREFERENCES
from ..templating import is_htmx, render
from .connect import available_providers

router = APIRouter()


@router.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, user: CurrentUser, session: DbSession, settings: AppSettings):
    return render(
        request,
        "settings.html",
        {
            "user": user,
            "preferences": list(PREFERENCES.values()),
            "links": queries.link_summaries(session, user.id),
            "providers": available_providers(settings),
        },
    )


@router.post("/links/{link_id}/delete", dependencies=[CsrfProtected])
def disconnect(link_id: RowId, user: CurrentUser, session: DbSession):
    link = _owned(queries.owned_link(session, user.id, link_id))
    # Connections, accounts and transactions are removed by ON DELETE CASCADE.
    session.delete(link)
    session.commit()
    return RedirectResponse("/settings", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/preferences/{field}", dependencies=[CsrfProtected])
def set_preference(
    request: Request, field: str, enabled: Annotated[bool, Form()], user: CurrentUser, session: DbSession
):
    preference = _owned(PREFERENCES.get(field))
    setattr(user, preference.field, enabled)
    session.commit()
    if not is_htmx(request):
        return RedirectResponse("/settings", status_code=status.HTTP_303_SEE_OTHER)
    return render(request, "partials/preferences_card.html", {"user": user, "preferences": list(PREFERENCES.values())})


@router.post("/links/{link_id}/visibility", dependencies=[CsrfProtected])
def set_link_visibility(
    request: Request, link_id: RowId, hidden: Annotated[bool, Form()], user: CurrentUser, session: DbSession
):
    link = _owned(queries.owned_link(session, user.id, link_id))
    link.hidden = hidden
    return _visibility_saved(request, session, user.id, link.id)


@router.post("/connections/{connection_id}/visibility", dependencies=[CsrfProtected])
def set_connection_visibility(
    request: Request, connection_id: RowId, hidden: Annotated[bool, Form()], user: CurrentUser, session: DbSession
):
    connection = _owned(queries.owned_connection(session, user.id, connection_id))
    connection.hidden = hidden
    return _visibility_saved(request, session, user.id, connection.link_id)


@router.post("/accounts/{account_id}/visibility", dependencies=[CsrfProtected])
def set_account_visibility(
    request: Request, account_id: RowId, hidden: Annotated[bool, Form()], user: CurrentUser, session: DbSession
):
    account = _owned(queries.owned_account(session, user.id, account_id))
    # Before the change, which this query would otherwise save, outside _visibility_saved.
    connection = _owned(session.get(Connection, account.connection_id))
    account.hidden = hidden
    return _visibility_saved(request, session, user.id, connection.link_id)


def _owned[T](item: T | None) -> T:
    """The item, or a 404 if it does not exist (or belongs to another user)."""
    if item is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    return item


def _visibility_saved(request: Request, session: Session, user_id: int, link_id: RowId) -> Response:
    """Commit, then re-render the link's card, since its children's toggles may have changed too."""
    try:
        session.commit()
    except StaleDataError:
        # Disconnected since it was read.
        raise HTTPException(status.HTTP_404_NOT_FOUND) from None
    if not is_htmx(request):
        return RedirectResponse("/settings", status_code=status.HTTP_303_SEE_OTHER)
    summary = _owned(next(iter(queries.link_summaries(session, user_id, link_id)), None))
    return render(request, "partials/link_card.html", {"summary": summary})
