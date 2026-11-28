"""Session-lifetime enforcement through each real backend's session I/O.

``test_session_absolute_timeout.py`` covers the pure decision with a fake backend; these
drive the same decision through the Flask, Quart and FastAPI session read/write
paths, so a backend whose session cannot be read or cleared from the auth hook
is caught.
"""

import asyncio
import time
from datetime import timedelta

import pytest
from dash import Dash, html

from dash_auth_async import BasicAuth, OIDCAuth

pytestmark = pytest.mark.usefixtures("reset_active_backend")

ONE_HOUR = timedelta(hours=1)
SEED = "/seed"
BACKENDS = ["flask", "quart", "fastapi"]


def _app(backend, age_seconds):
    """OIDC-protected app with a public ``/seed`` route that logs a user in
    whose login is ``age_seconds`` old."""
    pytest.importorskip("flask" if backend == "flask" else backend)
    kwargs = {} if backend == "flask" else {"backend": backend}
    app = Dash(f"session_absolute_timeout_{backend}", **kwargs)
    app.layout = html.Div("hi")
    oidc = OIDCAuth(
        app, secret_key="Test", public_routes=[SEED], session_absolute_timeout=ONE_HOUR
    )
    oidc.register_provider(
        "idp",
        client_id="x",
        client_secret="y",
        authorize_url="https://idp.example/auth",
        access_token_url="https://idp.example/token",
    )

    def user():
        return {"email": "a@b.com", "_auth_time": time.time() - age_seconds}

    if backend == "flask":
        import flask

        def seed():
            flask.session["user"] = user()
            return "ok"

        app.server.add_url_rule(SEED, view_func=seed)
    elif backend == "quart":
        import quart

        async def seed():
            quart.session["user"] = user()
            return "ok"

        app.server.add_url_rule(SEED, view_func=seed)
    else:
        from starlette.requests import Request
        from starlette.responses import PlainTextResponse
        from starlette.routing import Route

        async def seed(request: Request):
            request.session["user"] = user()
            return PlainTextResponse("ok")

        # Ahead of Dash's catch-all page route.
        app.server.router.routes.insert(0, Route(SEED, seed))
    return app


def _status_after_login(backend, age_seconds):
    """Seed a login of the given age, then return the status of ``GET /``."""
    app = _app(backend, age_seconds)
    if backend == "flask":
        client = app.server.test_client()
        assert client.get(SEED).status_code == 200
        return client.get("/").status_code
    if backend == "quart":

        async def run():
            client = app.server.test_client()
            assert (await client.get(SEED)).status_code == 200
            return (await client.get("/")).status_code

        return asyncio.run(run())

    from starlette.testclient import TestClient

    client = TestClient(app.server)
    assert client.get(SEED).status_code == 200
    return client.get("/", follow_redirects=False).status_code


@pytest.mark.parametrize("backend", BACKENDS)
def test_fresh_session_is_served(backend):
    assert _status_after_login(backend, age_seconds=10) == 200


@pytest.mark.parametrize("backend", BACKENDS)
def test_expired_session_is_redirected_to_login(backend):
    assert _status_after_login(backend, age_seconds=3700) == 302


def test_lifetime_without_a_session_does_not_crash_fastapi():
    """Regression: with ``session_absolute_timeout`` set but no ``secret_key`` (so no
    SessionMiddleware), reading the session to check expiry raised
    ``RuntimeError`` and every request returned a 500."""
    pytest.importorskip("fastapi")
    from starlette.testclient import TestClient

    app = Dash("session_absolute_timeout_no_session", backend="fastapi")
    app.layout = html.Div("hi")
    BasicAuth(app, {"alice": "secret"}, session_absolute_timeout=ONE_HOUR)

    client = TestClient(app.server)
    assert client.get("/", auth=("alice", "secret")).status_code == 200
    assert client.get("/").status_code == 401
