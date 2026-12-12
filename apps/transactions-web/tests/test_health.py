from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from transactions_web.app import create_app


def test_healthz_needs_no_login(client):
    response = client.get("/healthz", follow_redirects=False)

    assert response.status_code == 200
    assert response.text == "ok"
    assert response.headers["cache-control"] == "no-store"


def test_healthz_reveals_nothing_about_users(client, register):
    register("alice")
    client.cookies.clear()

    response = client.get("/healthz")

    assert response.text == "ok"


def test_healthz_fails_when_the_database_is_unusable(settings, tmp_path):
    app = create_app(settings)
    with TestClient(app, raise_server_exceptions=False) as client:
        # A database in a directory that doesn't exist can't be opened.
        app.state.engine = create_engine(f"sqlite:///{tmp_path / 'missing' / 'test.db'}")

        response = client.get("/healthz")

    assert response.status_code == 500
