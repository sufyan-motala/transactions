"""Adding a connection: pick a provider, then complete that provider's own setup flow.

Each provider has a form at ``templates/connect/<provider name>.html`` that ends
by posting a setup token to ``POST /connect/<provider name>``. For SimpleFIN the
user pastes the token; a widget-based provider such as Plaid would post the
token its widget returns.

Sample-data providers are offered only in demo mode, and only they are: a
public demo must never contact a real provider, and a real instance has no use
for sample data.
"""

from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse

from transactions_core import PROVIDERS, Provider, ProviderError

from .. import demo
from ..auth import CsrfProtected, CurrentUser
from ..config import Settings
from ..dependencies import AppSettings, Sync
from ..templating import flash_error, is_htmx, render

router = APIRouter()


def connect_template(provider: type[Provider]) -> str:
    return f"connect/{provider.name}.html"


def available_providers(settings: Settings) -> list[type[Provider]]:
    """Providers users may connect: sample-data ones in demo mode, real ones otherwise."""
    return [provider for provider in PROVIDERS.values() if provider.sample_data == settings.demo_mode]


@router.get("/connect", response_class=HTMLResponse)
def provider_picker(request: Request, user: CurrentUser, settings: AppSettings):
    if not is_htmx(request):
        return RedirectResponse("/settings", status_code=status.HTTP_303_SEE_OTHER)
    return render(request, "partials/provider_picker.html", {"providers": available_providers(settings)})


@router.get("/connect/{provider_name}", response_class=HTMLResponse)
def connect_form(request: Request, provider_name: str, user: CurrentUser, settings: AppSettings):
    """The provider's form: in place on the settings page via HTMX, or as its own page."""
    provider = _get_provider(provider_name, settings)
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
    settings: AppSettings,
    token: Annotated[str, Form()],
):
    provider = _get_provider(provider_name, settings)
    if settings.demo_mode and (error := demo.link_limit_error(request, user.id)):
        flash_error(request, error)
        return RedirectResponse("/settings", status_code=status.HTTP_303_SEE_OTHER)
    if settings.demo_mode:
        # Sample-data providers make up a seed from a blank token; whatever was posted doesn't matter.
        token = ""
    try:
        await sync.connect(user.id, provider.name, token)
    except ProviderError as e:
        flash_error(request, f"Could not connect: {e}")
        return RedirectResponse(f"/connect/{provider.name}", status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse("/settings", status_code=status.HTTP_303_SEE_OTHER)


def _get_provider(name: str, settings: Settings) -> type[Provider]:
    provider = PROVIDERS.get(name)
    if provider is None or provider not in available_providers(settings):
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    return provider
