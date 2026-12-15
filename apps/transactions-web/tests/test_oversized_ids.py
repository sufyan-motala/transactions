"""Ids too large for SQLite's 64-bit integers are a client error, not a crash."""

import pytest

HUGE = 2**70


@pytest.mark.parametrize(
    "method, path",
    [
        ("post", f"/links/{HUGE}/delete"),
        ("post", f"/links/{HUGE}/visibility"),
        ("post", f"/connections/{HUGE}/visibility"),
        ("post", f"/accounts/{HUGE}/visibility"),
        ("get", f"/transactions?before={HUGE}"),
    ],
)
def test_oversized_id_is_not_a_server_error(client, csrf, register, method, path):
    register()
    token = csrf()
    client.raise_server_exceptions = False
    response = (
        getattr(client, method)(path, data={"hidden": "true", "csrf_token": token})
        if method == "post"
        else client.get(path)
    )
    assert response.status_code in (404, 422)
