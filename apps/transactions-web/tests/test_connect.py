from transactions_core import PROVIDERS
from transactions_web.routes.connect import connect_template
from transactions_web.templating import TEMPLATES_DIR

HTMX = {"HX-Request": "true"}


def test_every_provider_has_a_connect_form():
    for provider in PROVIDERS.values():
        if provider.name != "fake":
            assert (TEMPLATES_DIR / connect_template(provider)).is_file(), provider.name


def test_settings_offers_each_provider(client, register):
    register()

    page = client.get("/settings").text

    assert 'hx-get="/connect/simplefin"' in page
    assert "SimpleFIN" in page


def test_choosing_simplefin_shows_its_setup_token_form(client, register):
    register()

    fragment = client.get("/connect/simplefin", headers=HTMX).text

    assert "<html" not in fragment
    assert "bridge.simplefin.org/simplefin/create" in fragment
    assert 'action="/connect/simplefin"' in fragment
    assert 'name="token"' in fragment


def test_connect_form_works_as_a_full_page_without_htmx(client, register):
    register()

    page = client.get("/connect/simplefin").text

    assert "<html" in page
    assert 'name="token"' in page


def test_back_to_provider_picker(client, register):
    register()

    assert "Choose how to connect" in client.get("/connect", headers=HTMX).text
    assert client.get("/connect", follow_redirects=False).headers["location"] == "/settings"


def test_unknown_provider_is_not_found(client, register):
    register()

    assert client.get("/connect/nope").status_code == 404


def test_connect_requires_login(client):
    assert client.get("/connect/simplefin", follow_redirects=False).status_code == 303
