"""Unit tests for the absolute session-lifetime feature (Issue 3 / S6).

Expiry enforcement lives entirely in ``Auth`` (auth.py): a pure decision over
the session user's ``_auth_time`` stamp, with no framework I/O. It is therefore
backend-agnostic *by construction* — a FakeBackend exercises the same code path
the Flask, Quart, and FastAPI backends all run, so these unit tests cover the
decision for all three at once. The backend-specific session read/write is
already exercised by the per-backend OIDC/Basic integration suites.
"""

import time
from datetime import timedelta
from types import SimpleNamespace

import pytest
from dash import Dash

from dash_auth_async.auth import Auth, as_timedelta
from dash_auth_async.backends import Backend
from dash_auth_async.oidc_auth import OIDCAuth

pytestmark = pytest.mark.usefixtures("reset_active_backend")

ONE_HOUR = timedelta(hours=1)
WS_PAYLOAD = {"output": "out.children", "inputs": []}


class FakeBackend(Backend):
    """In-memory backend so the decision logic runs without a framework."""

    def __init__(self):
        self.request = SimpleNamespace(path="/")
        self.session = {}
        self.registered_hook = None

    def has_request_context(self) -> bool:
        return True

    def register_auth_hook(self, server, needs_body, decide) -> None:
        self.registered_hook = (needs_body, decide)

    def url_for(self, endpoint: str, **values) -> str:
        return f"/{endpoint}"

    def redirect(self, location: str):
        return ("redirect", location)


class SessionAuth(Auth):
    """Auth whose authorization mirrors OIDC: a session user means logged in."""

    def __init__(self, app, session_absolute_timeout=None):
        super().__init__(
            app,
            backend=FakeBackend(),
            session_absolute_timeout=session_absolute_timeout,
        )

    def is_authorized(self):
        return "user" in self.session

    def login_request(self):
        return "LOGIN"


def _logged_in(auth, age_seconds=0.0):
    """Seed a session user whose login is ``age_seconds`` in the past."""
    auth.backend.session["user"] = {
        "email": "a@b.com",
        "_auth_time": time.time() - age_seconds,
    }


# --- HTTP path: expiry is enforced in _authorize ---


def test_expired_session_is_dropped_and_challenged():
    auth = SessionAuth(Dash(__name__), session_absolute_timeout=ONE_HOUR)
    _logged_in(auth, age_seconds=3700)  # > 1h old
    assert auth._authorize("/private", None) == "LOGIN"
    assert "user" not in auth.backend.session  # popped, so the cookie re-saves


def test_fresh_session_passes():
    auth = SessionAuth(Dash(__name__), session_absolute_timeout=ONE_HOUR)
    _logged_in(auth, age_seconds=10)  # well within 1h
    assert auth._authorize("/private", None) is None
    assert "user" in auth.backend.session


def test_no_lifetime_never_expires():
    auth = SessionAuth(Dash(__name__), session_absolute_timeout=None)
    _logged_in(auth, age_seconds=10**9)  # ancient
    assert auth._authorize("/private", None) is None
    assert "user" in auth.backend.session


@pytest.mark.parametrize("stamp", [{}, {"_auth_time": None}, {"_auth_time": "x"}])
def test_user_without_usable_stamp_is_expired(stamp):
    """With a lifetime configured, a session whose age cannot be bounded (no
    ``_auth_time``, e.g. written before the lifetime was turned on) must fail
    closed and be re-challenged, not live forever."""
    auth = SessionAuth(Dash(__name__), session_absolute_timeout=ONE_HOUR)
    auth.backend.session["user"] = {"email": "a@b.com", **stamp}
    assert auth._authorize("/private", None) == "LOGIN"
    assert "user" not in auth.backend.session
    assert auth.authorize_ws(WS_PAYLOAD, {"email": "a@b.com", **stamp}) is False


def test_unstamped_user_never_expires_without_a_lifetime():
    auth = SessionAuth(Dash(__name__), session_absolute_timeout=None)
    auth.backend.session["user"] = {"email": "a@b.com"}
    assert auth._authorize("/private", None) is None


# --- WebSocket path: expiry is enforced in authorize_ws ---


def test_authorize_ws_rejects_expired_user():
    auth = SessionAuth(Dash(__name__), session_absolute_timeout=ONE_HOUR)
    expired = {"email": "a@b.com", "_auth_time": time.time() - 3700}
    assert auth.authorize_ws(WS_PAYLOAD, expired) is False


def test_authorize_ws_allows_fresh_user():
    auth = SessionAuth(Dash(__name__), session_absolute_timeout=ONE_HOUR)
    fresh = {"email": "a@b.com", "_auth_time": time.time()}
    assert auth.authorize_ws(WS_PAYLOAD, fresh) is True


def test_authorize_ws_no_lifetime_ignores_stamp():
    auth = SessionAuth(Dash(__name__), session_absolute_timeout=None)
    ancient = {"email": "a@b.com", "_auth_time": time.time() - 10**9}
    assert auth.authorize_ws(WS_PAYLOAD, ancient) is True


# --- OIDC login: stamps _auth_time ---


@pytest.mark.parametrize("lifetime", [ONE_HOUR, None])
def test_after_logged_in_stamps_auth_time_only_with_a_lifetime(lifetime):
    """``after_logged_in`` stamps the login time on the session user.

    Built via ``__new__`` to exercise the method in isolation without the heavy
    OIDC provider/secret wiring that ``OIDCAuth.__init__`` requires.
    """
    auth = object.__new__(OIDCAuth)
    auth.app = Dash(__name__)
    auth.backend = FakeBackend()
    auth.log_signins = False
    auth._session_absolute_timeout = lifetime
    auth.get_oauth_client = lambda idp: SimpleNamespace(client_kwargs={"scope": ""})

    user = {"email": "a.b@mail.com", "groups": ["viewer"]}
    auth.after_logged_in(user, "oidc", {"userinfo": user})

    assert ("_auth_time" in auth.backend.session["user"]) is (lifetime is not None)


def test_after_logged_in_keeps_the_stamp_callback_already_set():
    """``callback()`` stamps the login before ``after_logged_in`` runs; the
    default ``after_logged_in`` must keep that stamp rather than re-stamp."""
    auth = object.__new__(OIDCAuth)
    auth.app = Dash(__name__)
    auth.backend = FakeBackend()
    auth.log_signins = False
    auth._session_absolute_timeout = ONE_HOUR
    auth.get_oauth_client = lambda idp: SimpleNamespace(client_kwargs={"scope": ""})

    user = {"email": "a.b@mail.com", "_auth_time": 1234}
    auth.after_logged_in(user, "oidc", {"userinfo": user})

    assert auth.backend.session["user"]["_auth_time"] == 1234


def test_ws_public_callback_does_not_expose_an_expired_user(monkeypatch):
    """A public callback over WS may run for an expired session, but must not
    see that session's user (HTTP pops it first; WS must match).

    Regression: the WS hook stashed the handshake user into ``_WS_AUTH_USER``
    whenever the callback was allowed, so ``check_groups`` inside a public
    callback still honoured an expired login.
    """
    from dash_auth_async.public_routes import PUBLIC_CALLBACKS
    from dash_auth_async.websocket_auth import (
        _AUTH_BY_SERVER,
        _WS_AUTH_USER,
        _authorize_ws_message,
    )

    app = Dash(__name__)
    auth = SessionAuth(app, session_absolute_timeout=ONE_HOUR)
    app.server.config[PUBLIC_CALLBACKS] = ["pub.children"]
    expired = {"email": "a@b.com", "groups": ["admin"], "_auth_time": 0.0}
    monkeypatch.setattr(
        "dash_auth_async.websocket_auth.get_active_backend",
        lambda: SimpleNamespace(ws_identity=lambda _ws: (app.server, expired)),
    )
    monkeypatch.setitem(_AUTH_BY_SERVER, app.server, auth)
    monkeypatch.setattr(app, "_setup_server", lambda: None)

    token = _WS_AUTH_USER.set(None)
    try:
        payload = {"output": "pub.children", "inputs": []}
        assert _authorize_ws_message(None, {"payload": payload}) is True
        assert _WS_AUTH_USER.get() is None
    finally:
        _WS_AUTH_USER.reset(token)


@pytest.mark.parametrize("is_async", [False, True])
def test_login_is_stamped_even_if_after_logged_in_skips_super(is_async, monkeypatch):
    """An ``after_logged_in`` override that never calls ``super()`` must still
    leave a login time on the user, or every session is born expired (and an
    SSO IdP bounces the browser in a redirect loop).
    """
    import asyncio

    seen = {}

    class NoSuperOIDC(OIDCAuth):
        def after_logged_in(self, user, idp, token):
            seen["user"] = user
            return "ok"

    def _token(*_a, **_kw):
        # A forged far-future claim must not survive: the stamp is ours.
        return {"userinfo": {"email": "a@b.com", "_auth_time": 9e18}}

    async def _atoken(*_a, **_kw):
        return _token()

    backend = FakeBackend()
    monkeypatch.setattr(
        backend, "oauth_authorize_access_token", _atoken if is_async else _token
    )
    monkeypatch.setattr(backend, "coerce_response", lambda rv: rv)
    auth = object.__new__(NoSuperOIDC)
    auth.backend = backend
    auth._session_absolute_timeout = ONE_HOUR
    auth.oauth = SimpleNamespace(_registry={"idp": None})
    auth.get_oauth_client = lambda idp: None
    auth.get_oauth_kwargs = lambda idp: {}
    if is_async:
        asyncio.run(auth._callback_async("idp"))
    else:
        auth.callback("idp")
    assert abs(seen["user"]["_auth_time"] - time.time()) < 60


# --- Durations accept seconds or a timedelta ---


@pytest.mark.parametrize("value", [3600, 3600.0, ONE_HOUR])
def test_as_timedelta_accepts_seconds_and_timedelta(value):
    assert as_timedelta(value, "x") == ONE_HOUR


@pytest.mark.parametrize("value", [0, -5, timedelta(0)])
def test_as_timedelta_rejects_non_positive(value):
    with pytest.raises(ValueError, match="x must be positive"):
        as_timedelta(value, "x")


def test_session_absolute_timeout_accepts_seconds():
    auth = SessionAuth(Dash(__name__), session_absolute_timeout=3600)
    assert auth._session_absolute_timeout == ONE_HOUR


@pytest.mark.parametrize("value", [1800, timedelta(minutes=30)])
def test_oidc_session_idle_timeout_accepts_seconds_and_timedelta(value):
    app = Dash(__name__)
    OIDCAuth(app, secret_key="Test!", session_idle_timeout=value)
    assert app.server.config["PERMANENT_SESSION_LIFETIME"] == timedelta(minutes=30)
