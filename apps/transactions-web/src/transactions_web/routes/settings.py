from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse

from transactions_core import PROVIDERS

from .. import queries
from ..auth import CsrfProtected, CurrentUser
from ..dependencies import DbSession
from ..templating import render

router = APIRouter()


@router.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, user: CurrentUser, session: DbSession):
    return render(
        request,
        "settings.html",
        {
            "user": user,
            "links": queries.link_summaries(session, user.id),
            "providers": list(PROVIDERS.values()),
        },
    )


@router.post("/links/{link_id}/delete", dependencies=[CsrfProtected])
def disconnect(link_id: int, user: CurrentUser, session: DbSession):
    link = queries.owned_link(session, user.id, link_id)
    if link is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    # Connections, accounts and transactions are removed by ON DELETE CASCADE.
    session.delete(link)
    session.commit()
    return RedirectResponse("/settings", status_code=status.HTTP_303_SEE_OTHER)
