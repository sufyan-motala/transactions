from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse

from transactions_core import PROVIDERS, ProviderError

from .. import queries
from ..auth import CsrfProtected, CurrentUser
from ..dependencies import DbSession, Sync
from ..templating import flash_error, render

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


@router.post("/links", dependencies=[CsrfProtected])
async def connect(
    request: Request,
    user: CurrentUser,
    sync: Sync,
    provider: Annotated[str, Form()],
    token: Annotated[str, Form()],
):
    try:
        await sync.connect(user.id, provider, token)
    except ProviderError as e:
        flash_error(request, f"Could not connect: {e}")
    return RedirectResponse("/settings", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/links/{link_id}/delete", dependencies=[CsrfProtected])
def disconnect(link_id: int, user: CurrentUser, session: DbSession):
    link = queries.owned_link(session, user.id, link_id)
    if link is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    # Connections, accounts and transactions are removed by ON DELETE CASCADE.
    session.delete(link)
    session.commit()
    return RedirectResponse("/settings", status_code=status.HTTP_303_SEE_OTHER)
