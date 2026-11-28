"""The session-expiry screen: deadline cookie, plain 401 and page script.

The pure cookie logic is tested directly; the rest drives real Flask, Quart and
FastAPI apps so a backend whose response hook can't see the session (or runs
before the view) is caught.
"""

import asyncio
import time
from datetime import timedelta

import pytest
from dash import Dash, html

from dash_auth_async import OIDCAuth
from dash_auth_async.session_expiry import (
    DEADLINE_COOKIE,
    deadline_cookie_header,
    page_script,
)

pytestmark = pytest.mark.usefixtures("reset_active_backend")

ONE_HOUR = timedelta(hours=1)
SEED = "/seed"
CALLBACK = "/_dash-update-component"
BODY = {"output": "out.children", "inputs": [], "changedPropIds": []}
BACKENDS = ["flask", "quart", "fastapi"]


# --- Pure cookie logic ---


def test_cookie_carries_server_time_and_earliest_deadline():
    user = {"_auth_time": 1000.0}
    header = deadline_cookie_header(
        user, {}, timedelta(seconds=600), timedelta(seconds=300), now=1100.0
    )
    assert header is not None
    # idle: 1100 + 600 = 1700; absolute: 1000 + 300 = 1300 -> earliest wins.
    assert header.startswith(f"{DEADLINE_COOKIE}=1100_1300;")
    assert "HttpOnly" not in header  # the page script must read it


def test_idle_only_deadline_restarts_now():
    header = deadline_cookie_header({}, {}, timedelta(seconds=60), None, now=50.0)
    assert header is not None
    assert header.startswith(f"{DEADLINE_COOKIE}=50_110;")


def test_secure_flag_follows_secure_session():
    header = deadline_cookie_header({}, {}, ONE_HOUR, None, secure=True, now=0.0)
    assert header is not None
    assert "; Secure" in header


def test_no_user_deletes_a_cookie_the_browser_still_holds():
    header = deadline_cookie_header(None, {DEADLINE_COOKIE: "1_2"}, ONE_HOUR, None)
    assert header is not None
    assert header.startswith(f"{DEADLINE_COOKIE}=;")
    assert "Max-Age=0" in header


def test_no_user_and_no_cookie_sets_nothing():
    assert deadline_cookie_header(None, {}, ONE_HOUR, None) is None


def test_absolute_only_without_a_stamp_sets_nothing():
    # No idle term and no usable login time: there is no deadline to report.
    assert deadline_cookie_header({}, {}, None, ONE_HOUR) is None


def test_page_script_cannot_be_closed_by_the_logout_url():
    script = page_script("/x</script><script>alert(1)//")
    assert "</script>" not in script
    assert '"/x\\u003c/script>' in script


# --- Through each real backend ---


def _app(backend, *, age_seconds=10, **timeouts):
    """OIDC app with a public ``/seed`` route that logs in a user whose login
    is ``age_seconds`` old."""
    pytest.importorskip("flask" if backend == "flask" else backend)
    kwargs = {} if backend == "flask" else {"backend": backend}
    app = Dash(f"session_expiry_{backend}", **kwargs)
    app.layout = html.Div("hi")
    OIDCAuth(
        app, secret_key="Test", public_routes=[SEED], **timeouts
    ).register_provider(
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

        app.server.router.routes.insert(0, Route(SEED, seed))
    return app


def _run(backend, app, steps):
    """Run ``(method, path)`` steps on one client; return per step
    ``(status, deadline Set-Cookie values, headers, body text)``."""

    def pick(cookies):
        return [c for c in cookies if c.startswith(f"{DEADLINE_COOKIE}=")]

    if backend == "flask":
        client = app.server.test_client()
        out = []
        for method, path in steps:
            r = client.post(path, json=BODY) if method == "POST" else client.get(path)
            out.append(
                (
                    r.status_code,
                    pick(r.headers.getlist("Set-Cookie")),
                    r.headers,
                    r.text,
                )
            )
        return out
    if backend == "quart":

        async def run():
            client = app.server.test_client()
            out = []
            for method, path in steps:
                if method == "POST":
                    r = await client.post(path, json=BODY)
                else:
                    r = await client.get(path)
                text = await r.get_data(as_text=True)
                cookies = pick(r.headers.getlist("Set-Cookie"))
                out.append((r.status_code, cookies, r.headers, text))
            return out

        return asyncio.run(run())

    from starlette.testclient import TestClient

    client = TestClient(app.server)
    out = []
    for method, path in steps:
        if method == "POST":
            r = client.post(path, json=BODY, follow_redirects=False)
        else:
            r = client.get(path, follow_redirects=False)
        cookies = pick(r.headers.get_list("set-cookie"))
        out.append((r.status_code, cookies, r.headers, r.text))
    return out


@pytest.mark.parametrize("backend", BACKENDS)
def test_login_response_and_page_carry_the_deadline(backend):
    app = _app(backend, session_absolute_timeout=ONE_HOUR)
    (_, seed_cookies, _, _), (status, page_cookies, _, page) = _run(
        backend, app, [("GET", SEED), ("GET", "/")]
    )
    # The response that logs the user in already carries it: the hook reads
    # the session after the view ran.
    assert len(seed_cookies) == 1
    assert status == 200
    assert len(page_cookies) == 1
    server_now, deadline = page_cookies[0].split(";")[0].split("=")[1].split("_")
    assert int(deadline) - int(server_now) == pytest.approx(3600 - 10, abs=2)
    assert DEADLINE_COOKIE in page  # the inline script is rendered


@pytest.mark.parametrize("backend", BACKENDS)
def test_expired_callback_gets_401_and_cookie_deleted(backend):
    app = _app(backend, age_seconds=3700, session_absolute_timeout=ONE_HOUR)
    _, (status, cookies, _, _) = _run(backend, app, [("GET", SEED), ("POST", CALLBACK)])
    assert status == 401
    assert len(cookies) == 1
    assert "Max-Age=0" in cookies[0]


@pytest.mark.parametrize("backend", BACKENDS)
def test_anonymous_callback_gets_401_but_no_cookie(backend):
    app = _app(backend, session_idle_timeout=ONE_HOUR)
    ((status, cookies, _, _),) = _run(backend, app, [("POST", CALLBACK)])
    assert status == 401
    assert cookies == []


@pytest.mark.parametrize("backend", BACKENDS)
def test_without_a_timeout_nothing_changes(backend):
    app = _app(backend)
    assert app._inline_scripts == []
    ((_, seed_cookies, _, _),) = _run(backend, app, [("GET", SEED)])
    assert seed_cookies == []
    ((status, cookies, _, _),) = _run(backend, _app(backend), [("POST", CALLBACK)])
    assert status == 302  # the inherited login redirect
    assert cookies == []


@pytest.mark.parametrize(
    ("dash_kwargs", "logout_route", "expected"),
    [
        # Proxy strips "/app": the browser must request it with the prefix.
        (
            {"requests_pathname_prefix": "/app/", "routes_pathname_prefix": "/"},
            "/oidc/logout",
            "/app/oidc/logout",
        ),
        (
            {"requests_pathname_prefix": "/app/", "routes_pathname_prefix": "/"},
            "/bye",
            "/app/bye",
        ),
        # No proxy: the OIDC routes live at the server root, outside "/app/".
        ({"url_base_pathname": "/app/"}, "/oidc/logout", "/oidc/logout"),
        ({}, "/oidc/logout", "/oidc/logout"),
    ],
)
def test_page_script_sends_the_browser_to_the_proxied_logout_url(
    dash_kwargs, logout_route, expected
):
    """Regression: behind a prefix-stripping proxy the script navigated to the
    server-side route, outside the app, instead of the browser-facing URL."""
    app = Dash("session_expiry_prefix", **dash_kwargs)
    OIDCAuth(
        app,
        secret_key="Test",
        logout_route=logout_route,
        session_absolute_timeout=ONE_HOUR,
    )
    (script,) = app._inline_scripts
    assert f'var LOGOUT = "{expected}";' in script


def test_custom_backend_without_the_cookie_hook_gets_no_cookie():
    """The base ``register_response_cookie`` is a no-op: a custom backend that
    doesn't implement it simply doesn't get the expiry screen."""
    from dash_auth_async.backends import Backend

    class CustomBackend(Backend):  # implements only the abstract methods
        def has_request_context(self):
            return False

        def register_auth_hook(self, server, needs_body, decide):
            pass

        def url_for(self, endpoint, **values):
            return endpoint

        def redirect(self, location):
            return location

    calls = []
    backend = CustomBackend()
    backend.register_response_cookie(object(), lambda *a: calls.append(a))
    assert calls == []


def test_fastapi_cookie_middleware_passes_lifespan_through():
    """The cookie middleware only touches HTTP responses; lifespan (and
    WebSocket) traffic must reach the app untouched, or startup breaks."""
    pytest.importorskip("fastapi")
    from starlette.testclient import TestClient

    app = _app("fastapi", session_absolute_timeout=ONE_HOUR)
    with TestClient(app.server) as client:  # runs lifespan startup/shutdown
        assert client.get(SEED).status_code == 200


def test_ignored_idle_timeout_does_not_drive_the_page_deadline():
    """Regression: with a user-installed SessionMiddleware on FastAPI,
    ``session_idle_timeout`` is ignored server-side; the page must not get an
    idle deadline (and log out) the server doesn't enforce."""
    pytest.importorskip("fastapi")
    from starlette.middleware.sessions import SessionMiddleware

    app = Dash("session_expiry_ignored_idle", backend="fastapi")
    app.layout = html.Div("hi")
    app.server.add_middleware(SessionMiddleware, secret_key="mine")
    with pytest.warns(UserWarning, match="session_idle_timeout is ignored"):
        auth = OIDCAuth(app, secret_key="Test", session_idle_timeout=ONE_HOUR)
    assert auth._session_idle_timeout is None
    assert app._inline_scripts == []
