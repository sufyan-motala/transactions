"""Non-ASCII values compared against secrets are refused, never a 500.

``secrets.compare_digest`` and ``hmac.compare_digest`` raise ``TypeError`` for a ``str``
holding non-ASCII characters, so client-supplied tokens must not reach them as text.
"""

from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from transactions_web.app import create_app

NON_ASCII = ["é", "token-ü", "\u2603", "\U0001f600"]


@pytest.mark.parametrize("value", NON_ASCII)
def test_non_ascii_csrf_form_field_is_forbidden(client, register, value):
    register()
    response = client.post("/logout", data={"csrf_token": value}, follow_redirects=False)
    assert response.status_code == 403


@pytest.mark.parametrize("value", ["é", "token-ÿ"])
def test_non_ascii_csrf_header_is_forbidden(client, register, value):
    register()
    # Starlette decodes header bytes as latin-1, so these arrive as non-ASCII text.
    response = client.post("/logout", headers={"X-CSRF-Token": value.encode("latin-1")}, follow_redirects=False)
    assert response.status_code == 403


def test_valid_csrf_token_still_accepted(client, register, csrf):
    register()
    response = client.post("/logout", data={"csrf_token": csrf()}, follow_redirects=False)
    assert response.status_code == 303


@pytest.mark.parametrize("marker", ["1.é", "1700000000.\u2603", "1.\U0001f600"])
def test_non_ascii_demo_marker_starts_a_sandbox(settings, marker):
    with TestClient(create_app(replace(settings, demo_mode=True))) as client:
        response = client.get("/", params={"sandbox": marker}, follow_redirects=False)
    assert response.status_code == 303
    assert "sandbox=" in response.headers["location"]
