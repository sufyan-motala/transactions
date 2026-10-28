"""Adding a connection: pick a provider, then complete that provider's own setup flow.

Each provider has a form at ``templates/connect/<provider name>.html`` that ends
by posting a setup token to ``POST /connect/<provider name>``. For SimpleFIN the
user pastes the token; a widget-based provider such as Plaid would post the
token its widget returns.
"""

from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse

from transactions_core import PROVIDERS, Provider, ProviderError

from ..auth import CsrfProtected, CurrentUser
from ..dependencies import Sync
from ..templating import flash_error, is_htmx, render

router = APIRouter()


def connect_template(provider: type[Provider]) -> str:
    return f"connect/{provider.name}.html"


@router.get("/connect", response_class=HTMLResponse)
def provider_picker(request: Request, user: CurrentUser):
    if not is_htmx(request):
        return RedirectResponse("/settings", status_code=status.HTTP_303_SEE_OTHER)
    return render(request, "partials/provider_picker.html", {"providers": list(PROVIDERS.values())})


@router.get("/connect/{provider_name}", response_class=HTMLResponse)
def connect_form(request: Request, provider_name: str, user: CurrentUser):
    """The provider's form: in place on the settings page via HTMX, or as its own page."""
    provider = _get_provider(provider_name)
    context = {"provider": provider, "form_template": connect_template(provider)}
    if is_htmx(request):
        return render(request, connect_template(provider), context)
    return render(request, "connect.html", context)


@router.post("/connect/{provider_name}", dependencies=[CsrfProtected])
async def connect(
    request: Request,
    provider_name: str,
    user: CurrentUser,
    sync: Sync,
    token: Annotated[str, Form()],
):
    provider = _get_provider(provider_name)
    try:
        await sync.connect(user.id, provider.name, token)
    except ProviderError as e:
        flash_error(request, f"Could not connect: {e}")
        return RedirectResponse(f"/connect/{provider.name}", status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse("/settings", status_code=status.HTTP_303_SEE_OTHER)


def _get_provider(name: str) -> type[Provider]:
    provider = PROVIDERS.get(name)
    if provider is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    return provider
