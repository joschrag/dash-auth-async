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

from dash_auth_async.auth import Auth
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

    def __init__(self, app, session_lifetime=None):
        super().__init__(app, backend=FakeBackend(), session_lifetime=session_lifetime)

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
    auth = SessionAuth(Dash(__name__), session_lifetime=ONE_HOUR)
    _logged_in(auth, age_seconds=3700)  # > 1h old
    assert auth._authorize("/private", None) == "LOGIN"
    assert "user" not in auth.backend.session  # popped, so the cookie re-saves


def test_fresh_session_passes():
    auth = SessionAuth(Dash(__name__), session_lifetime=ONE_HOUR)
    _logged_in(auth, age_seconds=10)  # well within 1h
    assert auth._authorize("/private", None) is None
    assert "user" in auth.backend.session


def test_no_lifetime_never_expires():
    auth = SessionAuth(Dash(__name__), session_lifetime=None)
    _logged_in(auth, age_seconds=10**9)  # ancient
    assert auth._authorize("/private", None) is None
    assert "user" in auth.backend.session


@pytest.mark.parametrize("stamp", [{}, {"_auth_time": None}, {"_auth_time": "x"}])
def test_user_without_usable_stamp_is_expired(stamp):
    """With a lifetime configured, a session whose age cannot be bounded (no
    ``_auth_time``, e.g. written before the lifetime was turned on) must fail
    closed and be re-challenged, not live forever."""
    auth = SessionAuth(Dash(__name__), session_lifetime=ONE_HOUR)
    auth.backend.session["user"] = {"email": "a@b.com", **stamp}
    assert auth._authorize("/private", None) == "LOGIN"
    assert "user" not in auth.backend.session
    assert auth.authorize_ws(WS_PAYLOAD, {"email": "a@b.com", **stamp}) is False


def test_unstamped_user_never_expires_without_a_lifetime():
    auth = SessionAuth(Dash(__name__), session_lifetime=None)
    auth.backend.session["user"] = {"email": "a@b.com"}
    assert auth._authorize("/private", None) is None


# --- WebSocket path: expiry is enforced in authorize_ws ---


def test_authorize_ws_rejects_expired_user():
    auth = SessionAuth(Dash(__name__), session_lifetime=ONE_HOUR)
    expired = {"email": "a@b.com", "_auth_time": time.time() - 3700}
    assert auth.authorize_ws(WS_PAYLOAD, expired) is False


def test_authorize_ws_allows_fresh_user():
    auth = SessionAuth(Dash(__name__), session_lifetime=ONE_HOUR)
    fresh = {"email": "a@b.com", "_auth_time": time.time()}
    assert auth.authorize_ws(WS_PAYLOAD, fresh) is True


def test_authorize_ws_no_lifetime_ignores_stamp():
    auth = SessionAuth(Dash(__name__), session_lifetime=None)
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
    auth._session_lifetime = lifetime
    auth.get_oauth_client = lambda idp: SimpleNamespace(client_kwargs={"scope": ""})

    user = {"email": "a.b@mail.com", "groups": ["viewer"]}
    auth.after_logged_in(user, "oidc", {"userinfo": user})

    assert ("_auth_time" in auth.backend.session["user"]) is (lifetime is not None)
