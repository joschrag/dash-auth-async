"""The expiry script in a real browser: an ended session lands on the logout page.

The server half (deadline cookie, plain 401) is covered per backend in
``tests/unit/test_session_expiry.py``; the script is the same on every backend,
so Flask covers the HTTP paths and Quart/FastAPI the WebSocket one.
"""

import time

import flask
import pytest
from dash import Dash, Input, Output, html
from selenium.webdriver.support.ui import WebDriverWait

from dash_auth_async import OIDCAuth

pytestmark = pytest.mark.usefixtures("reset_active_backend")

SEED = "/seed"
DROP = "/drop"
# The runner's readiness probe GETs "/" and follows the login redirect; an
# unresolvable IdP host fails it, and the runner's restart wedges Quart. Point
# the stub IdP at a public route of the app itself so the probe gets a 200.
IDP = {
    "client_id": "x",
    "client_secret": "y",
    "authorize_url": SEED,
    "access_token_url": "https://idp.example/token",
}


def _app(absolute_seconds):
    app = Dash(__name__)
    app.layout = html.Div([html.Button("go", id="btn"), html.Div(id="out")])

    @app.callback(Output("out", "children"), Input("btn", "n_clicks"))
    def show(n):
        return f"clicks {n}"

    OIDCAuth(
        app,
        secret_key="Test",
        public_routes=[SEED, DROP],
        session_absolute_timeout=absolute_seconds,
    ).register_provider("idp", **IDP)

    def seed():
        flask.session["user"] = {"email": "a@b.com", "_auth_time": time.time()}
        return "ok"

    def drop():
        flask.session.clear()
        return "dropped"

    app.server.add_url_rule(SEED, view_func=seed)
    app.server.add_url_rule(DROP, view_func=drop)
    return app


def _open_logged_in(dash_br, dash_thread_server, app):
    dash_thread_server(app)
    dash_br.driver.get(dash_thread_server.url + SEED)
    dash_br.driver.get(dash_thread_server.url + "/")
    dash_br.wait_for_text_to_equal("#out", "clicks None")


def _wait_for_logout_page(dash_br, timeout):
    WebDriverWait(dash_br.driver, timeout).until(
        lambda d: d.current_url.endswith("/oidc/logout")
    )
    assert "Logged out successfully" in dash_br.driver.page_source


def test_se001_page_moves_to_logout_page_when_deadline_passes(
    dash_br, dash_thread_server
):
    # No request after page load: only the timer can notice the expiry.
    _open_logged_in(dash_br, dash_thread_server, _app(absolute_seconds=3))
    _wait_for_logout_page(dash_br, timeout=15)


def test_se002_next_callback_after_session_ends_moves_to_logout_page(
    dash_br, dash_thread_server
):
    _open_logged_in(dash_br, dash_thread_server, _app(absolute_seconds=3600))
    # End the session behind the script's back (an XHR the script doesn't
    # watch), as a logout in another tab would. The deadline is an hour away,
    # so only the check after the next callback can notice.
    dash_br.driver.execute_script(
        """
        var x = new XMLHttpRequest();
        x.open("GET", arguments[0], false);
        x.send();
        """,
        DROP,
    )
    dash_br.find_element("#btn").click()
    _wait_for_logout_page(dash_br, timeout=10)


def _add_async_seed(app, backend):
    user = {"email": "a@b.com", "_auth_time": time.time()}
    if backend == "quart":
        import quart

        async def seed():
            quart.session["user"] = user
            return "ok"

        app.server.add_url_rule(SEED, view_func=seed)
        return
    from starlette.responses import PlainTextResponse
    from starlette.routing import Route

    async def seed_fastapi(request):
        request.session["user"] = user
        return PlainTextResponse("ok")

    app.server.router.routes.insert(0, Route(SEED, seed_fastapi))


@pytest.mark.parametrize("backend", ["quart", "fastapi"])
def test_se003_websocket_4401_moves_to_logout_page(
    dash_br, dash_thread_server, backend
):
    pytest.importorskip(backend)
    app = Dash(__name__, backend=backend, websocket_callbacks=True)
    app.layout = html.Div([html.Button("go", id="btn"), html.Div(id="out")])

    @app.callback(Output("out", "children"), Input("btn", "n_clicks"), websocket=True)
    def show(n):
        return f"clicks {n}"

    OIDCAuth(
        app, secret_key="Test", public_routes=[SEED], session_absolute_timeout=3600
    ).register_provider("idp", **IDP)
    _add_async_seed(app, backend)
    _open_logged_in(dash_br, dash_thread_server, app)
    # Log out behind the script's back: this closes the authenticated socket,
    # the renderer reconnects anonymously, and the next callback is refused
    # with 4401 -- over the socket, so no response cookie can tell the page.
    dash_br.driver.execute_script(
        """
        var x = new XMLHttpRequest();
        x.open("GET", arguments[0], false);
        x.send();
        """,
        "/oidc/logout",
    )
    dash_br.find_element("#btn").click()
    _wait_for_logout_page(dash_br, timeout=15)
