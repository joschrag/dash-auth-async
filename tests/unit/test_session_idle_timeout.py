"""``session_idle_timeout`` is a sliding idle timeout on every backend."""

import asyncio
import time

import flask
import pytest

from dash_auth_async.backends import FlaskBackend

MAX_AGE = 60


@pytest.fixture
def clock(monkeypatch):
    """Shift the clock itsdangerous signs and checks cookie timestamps with."""
    offset = {"s": 0.0}
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + offset["s"])
    return offset


def test_oidc_auth_accepts_a_backend_with_the_2_0_setup_session_signature():
    """Regression: ``OIDCAuth`` always passed ``max_age=``, so a custom backend
    overriding ``setup_session`` without it (the 2.0 signature) raised
    ``TypeError`` at construction, even with no idle timeout set."""
    pytest.importorskip("authlib", reason="OIDC extra dependencies are not installed")
    from dash import Dash

    from dash_auth_async import OIDCAuth

    calls = []

    class OldBackend(FlaskBackend):
        # The 2.0 signature without max_age is the trigger under test.
        def setup_session(self, server, secret_key, secure_session=False):  # ty: ignore[invalid-method-override]
            calls.append(secret_key)
            super().setup_session(server, secret_key, secure_session)

    OIDCAuth(Dash(__name__), secret_key="Test!", backend=OldBackend())
    assert calls == ["Test!"]


def _flask_app(max_age):
    app = flask.Flask(__name__)
    FlaskBackend().setup_session(app, "Test!", max_age=max_age)

    @app.route("/login")
    def login():
        flask.session["user"] = {"email": "a@b.c"}
        return "ok"

    @app.route("/whoami")
    def whoami():
        return str(flask.session.get("user"))

    return app


def test_flask_session_expires_after_idle_time(clock):
    client = _flask_app(MAX_AGE).test_client()
    client.get("/login")
    clock["s"] = MAX_AGE + 5
    assert client.get("/whoami").text == "None"


def test_flask_session_slides_while_active(clock):
    client = _flask_app(MAX_AGE).test_client()
    client.get("/login")
    # Each request inside the window re-signs the cookie, so the session
    # outlives MAX_AGE in total as long as no single gap exceeds it.
    for step in (40, 80, 120):
        clock["s"] = step
        assert client.get("/whoami").text == "{'email': 'a@b.c'}"


def test_flask_anonymous_visitor_gets_no_cookie():
    client = _flask_app(MAX_AGE).test_client()
    assert "Set-Cookie" not in client.get("/whoami").headers


def test_flask_without_max_age_keeps_session_non_permanent():
    client = _flask_app(None).test_client()
    cookie = client.get("/login").headers["Set-Cookie"]
    assert "Expires" not in cookie


def test_quart_session_expires_after_idle_time(clock):
    quart = pytest.importorskip("quart")
    from dash_auth_async.backends import QuartBackend

    app = quart.Quart(__name__)
    QuartBackend().setup_session(app, "Test!", max_age=MAX_AGE)

    @app.route("/login")
    async def login():
        quart.session["user"] = {"email": "a@b.c"}
        return "ok"

    @app.route("/whoami")
    async def whoami():
        return str(quart.session.get("user"))

    async def run():
        client = app.test_client()
        await client.get("/login")
        clock["s"] = 40
        active = await (await client.get("/whoami")).get_data(as_text=True)
        clock["s"] = 40 + MAX_AGE + 5
        expired = await (await client.get("/whoami")).get_data(as_text=True)
        return active, expired

    assert asyncio.run(run()) == ("{'email': 'a@b.c'}", "None")


def _fastapi_app(max_age):
    fastapi = pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from dash_auth_async.backends import FastAPIBackend

    app = fastapi.FastAPI()
    FastAPIBackend().setup_session(app, "Test!", max_age=max_age)

    @app.get("/login")
    def login(request: fastapi.Request):
        request.session["user"] = {"email": "a@b.c"}
        return "ok"

    @app.get("/whoami")
    def whoami(request: fastapi.Request):
        return str(request.session.get("user"))

    return app, TestClient(app)


def test_fastapi_session_expires_after_idle_time(clock):
    _, client = _fastapi_app(MAX_AGE)
    client.get("/login")
    clock["s"] = 40
    assert client.get("/whoami").json() == "{'email': 'a@b.c'}"
    clock["s"] = 40 + MAX_AGE + 5
    assert client.get("/whoami").json() == "None"


def test_fastapi_without_max_age_keeps_starlette_default():
    pytest.importorskip("fastapi")
    from starlette.middleware.sessions import SessionMiddleware

    app, _ = _fastapi_app(None)
    sm = next(m for m in app.user_middleware if m.cls is SessionMiddleware)
    assert "max_age" not in sm.kwargs


def test_fastapi_warns_when_user_middleware_already_installed():
    fastapi = pytest.importorskip("fastapi")
    from starlette.middleware.sessions import SessionMiddleware

    from dash_auth_async.backends import FastAPIBackend

    app = fastapi.FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="mine")
    with pytest.warns(UserWarning, match="session_idle_timeout is ignored"):
        assert FastAPIBackend().setup_session(app, "Test!", max_age=MAX_AGE) is None
