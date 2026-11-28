"""The documented ways to customise the logout page work on every backend.

``logout_page`` as an HTML string or a backend-native response, and a subclass
overriding ``logout()`` (see "Custom logout page" in ``docs/oidc.md``).
"""

import asyncio

import pytest
from dash import Dash, html

pytest.importorskip("authlib", reason="OIDC extra dependencies are not installed")

from dash_auth_async import OIDCAuth

pytestmark = pytest.mark.usefixtures("reset_active_backend")

BACKENDS = ["flask", "quart", "fastapi"]
ROUTE = "/signed-out"


def _native_response(backend):
    """An HTML response with a custom header, in the backend's own class."""
    # Runs before _app()'s skip: without the extra, skip instead of erroring.
    pytest.importorskip("flask" if backend == "flask" else backend)
    if backend == "flask":
        import flask

        return flask.Response("<h1>Bye</h1>", headers={"X-Bye": "1"})
    if backend == "quart":
        import quart

        return quart.Response("<h1>Bye</h1>", headers={"X-Bye": "1"})
    from starlette.responses import HTMLResponse

    return HTMLResponse("<h1>Bye</h1>", headers={"X-Bye": "1"})


def _native_redirect(backend, url):
    if backend == "flask":
        import flask

        return flask.redirect(url)
    if backend == "quart":
        import quart

        return quart.redirect(url)
    from starlette.responses import RedirectResponse

    return RedirectResponse(url, status_code=302)


def _get(backend, app, path):
    """GET ``path`` twice (the page object is reused); return (status, headers, text)."""
    if backend == "flask":
        client = app.server.test_client()
        return [
            (r.status_code, r.headers, r.get_data(as_text=True))
            for r in (client.get(path), client.get(path))
        ]
    if backend == "quart":

        async def run():
            client = app.server.test_client()
            out = []
            for _ in range(2):
                r = await client.get(path)
                out.append((r.status_code, r.headers, await r.get_data(as_text=True)))
            return out

        return asyncio.run(run())
    from starlette.testclient import TestClient

    client = TestClient(app.server)
    return [
        (r.status_code, r.headers, r.text)
        for r in (
            client.get(path, follow_redirects=False),
            client.get(path, follow_redirects=False),
        )
    ]


def _app(backend, auth_cls=OIDCAuth, **kwargs):
    pytest.importorskip("flask" if backend == "flask" else backend)
    dash_kwargs = {} if backend == "flask" else {"backend": backend}
    app = Dash(f"logout_page_{backend}", **dash_kwargs)
    app.layout = html.Div("x")
    auth_cls(app, secret_key="Test", logout_route=ROUTE, **kwargs).register_provider(
        "idp",
        client_id="x",
        client_secret="y",
        authorize_url="https://idp.example/auth",
        access_token_url="https://idp.example/token",
    )
    return app


@pytest.mark.parametrize("backend", BACKENDS)
def test_logout_page_html_string(backend):
    app = _app(backend, logout_page="<h1>You are signed out</h1>")
    for status, headers, text in _get(backend, app, ROUTE):
        assert status == 200
        assert headers["Content-Type"].startswith("text/html")
        assert text == "<h1>You are signed out</h1>"


@pytest.mark.parametrize("backend", BACKENDS)
def test_logout_page_native_response(backend):
    app = _app(backend, logout_page=_native_response(backend))
    for status, headers, text in _get(backend, app, ROUTE):
        assert status == 200
        assert headers["X-Bye"] == "1"
        assert text == "<h1>Bye</h1>"


@pytest.mark.parametrize("backend", BACKENDS)
def test_logout_override_returns_its_own_response(backend):
    calls = []

    class MyOIDCAuth(OIDCAuth):
        def logout(self):
            calls.append(super().logout())
            return _native_redirect(backend, "https://example.com/goodbye")

    app = _app(backend, auth_cls=MyOIDCAuth)
    for status, headers, _ in _get(backend, app, ROUTE):
        assert status == 302
        assert headers["Location"] == "https://example.com/goodbye"
    assert len(calls) == 2  # super().logout() ran on every request
