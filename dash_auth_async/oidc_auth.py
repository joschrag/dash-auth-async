"""OpenID Connect authentication for Dash on Flask, Quart and FastAPI backends."""

import inspect
import logging
import math
import os
import re
from datetime import timedelta
from html import escape
from typing import TYPE_CHECKING

import dash
from authlib.integrations.base_client import OAuthError
from authlib.integrations.flask_client import OAuth
from flask import Response
from werkzeug.routing import Map, Rule

from dash_auth_async.auth import Auth, Duration, as_timedelta

from .backends import Backend, detect_backend
from .session_expiry import deadline_cookie_header, page_script
from .stream_revocation import (
    SESSION_ID_KEY,
    ensure_session_id,
    revoke_session_streams,
)
from .websocket_auth import WS_CLIENT_COOKIE, close_authenticated_ws

if TYPE_CHECKING:
    from authlib.integrations.flask_client.apps import (
        FlaskOAuth1App,
        FlaskOAuth2App,
    )

    from dash_auth_async.quart_client import OAuth as QuartOAuth, QuartOAuth2App


class OIDCAuth(Auth):
    """Implements auth via OpenID."""

    def __init__(  # noqa: PLR0913, PLR0917 — configuration constructor
        self,
        app: dash.Dash,
        secret_key: str | None = None,
        force_https_callback: bool | str | None = None,
        login_route: str = "/oidc/<idp>/login",
        logout_route: str = "/oidc/logout",
        callback_route: str = "/oidc/<idp>/callback",
        idp_selection_route: str | None = None,
        log_signins: bool = False,
        public_routes: list | None = None,
        logout_page: str | Response | None = None,
        secure_session: bool = False,
        backend: Backend | None = None,
        session_idle_timeout: Duration | None = None,
        session_absolute_timeout: Duration | None = None,
    ):
        """Secure a Dash app through OpenID Connect.

        Parameters
        ----------
        app : Dash
            The Dash app to secure
        secret_key : str, optional
            A string to protect the Flask session, by default None.
            Generate a secret key in your Python session
            with the following commands:
            >>> import os
            >>> import base64
            >>> base64.b64encode(os.urandom(30)).decode('utf-8')
            Note that you should not do this dynamically:
            you should create a key and then assign the value of
            that key in your code.
        force_https_callback : Union[bool, str], optional
            Whether to force redirection to https, by default None
            This is useful when the HTTPS termination is upstream of the server
            If a string is passed, this will check for the existence of
            an envvar with that name and force https callback if it exists.
        login_route : str, optional
            The route for the login function, it requires a <idp>
            placeholder, by default "/oidc/<idp>/login".
        logout_route : str, optional
            The route for the logout function, by default "/oidc/logout".
        callback_route : str, optional
            The route for the OIDC redirect URI, it requires a <idp>
            placeholder, by default "/oidc/<idp>/callback".

            NOTE: login_route, logout_route, and callback_route are
            registered directly on the Flask server at the paths given here,
            regardless of any ``url_base_pathname`` or
            ``routes_pathname_prefix`` set on the Dash app. If your app is
            deployed under a prefix (e.g. ``url_base_pathname="/app/"``), the
            OIDC routes still live at the server root (e.g.
            ``/oidc/<idp>/callback``), NOT under the prefix. Configure your
            IDP's redirect URI accordingly.
        idp_selection_route : str, optional
            The route for the IDP selection function, by default None
        log_signins : bool, optional
            Whether to log signins, by default False
        public_routes : list, optional
            List of public routes, routes should follow the
            Flask route syntax
        logout_page : str or Response, optional
            Page seen by the user after logging out,
            by default None which will default to a simple logged out message
        secure_session: bool, optional
            Whether to restrict the session cookie to HTTPS, by default False.
            On Flask/Quart this sets SESSION_COOKIE_SECURE and
            SESSION_COOKIE_HTTPONLY; on FastAPI it sets the Starlette
            SessionMiddleware ``https_only`` flag (HttpOnly is always on).
        backend : Backend, optional
            Framework adapter to use, by default None (detected from the
            server type).
        session_idle_timeout : int, float or datetime.timedelta, optional
            Idle timeout (seconds or a ``timedelta``): the login expires
            this long after the user's last request, by default None (the framework default).
            Ends the local session only, not the session at the IdP.
        session_absolute_timeout : int, float or datetime.timedelta, optional
            Absolute lifetime of a login session (seconds or a
            ``timedelta``), by default None (no expiry).
            When set, a session whose login is older than this is rejected on
            every request (and over WebSocket) and the user is redirected to
            re-authenticate. The login time is stamped on the IdP ``user``
            dict before ``after_logged_in`` runs; an override that stores a
            *different* dict as ``session["user"]`` must copy ``_auth_time``.

        Raises:
            RuntimeError: if ``app.server.secret_key`` is not defined.
            Exception: if the login or callback route lacks an ``<idp>``
                placeholder.
        """
        super().__init__(
            app,
            public_routes=public_routes,
            backend=backend,
            session_absolute_timeout=session_absolute_timeout,
        )

        if isinstance(force_https_callback, str):
            self.force_https_callback = force_https_callback in os.environ
        elif force_https_callback is not None:
            self.force_https_callback = force_https_callback
        else:
            self.force_https_callback = False

        self.login_route = login_route
        self.logout_route = logout_route
        self.callback_route = callback_route
        self.log_signins = log_signins
        self.idp_selection_route = idp_selection_route
        self.logout_page = logout_page
        # Built once: is_authorized runs on every protected request.
        self._oidc_routes = Map(
            [
                Rule(x)
                for x in (
                    login_route,
                    logout_route,
                    callback_route,
                    idp_selection_route,
                )
                if x
            ]
        ).bind("")

        max_age = as_timedelta(session_idle_timeout, "session_idle_timeout")
        # Pass max_age only when set: a custom Backend overriding the 2.0
        # setup_session signature (no max_age) keeps working without a timeout.
        extra = (
            {} if max_age is None else {"max_age": math.ceil(max_age.total_seconds())}
        )
        applied = self.backend.setup_session(
            app.server, secret_key, secure_session, **extra
        )

        if not self.backend.session_configured(app.server):
            raise RuntimeError("""
                app.server.secret_key is missing.
                Generate a secret key in your Python session
                with the following commands:
                >>> import os
                >>> import base64
                >>> base64.b64encode(os.urandom(30)).decode('utf-8')
                and assign it to the property app.server.secret_key
                (where app is your dash app instance), or pass is as
                the secret_key argument to OIDCAuth.__init__.
                Note that you should not do this dynamically:
                you should create a key and then assign the value of
                that key in your code/via a secret.
                """)

        self.oauth = self.backend.make_oauth(app.server)

        # Expiry screen: tell the page its deadline and send it to the logout
        # page when it passes (see session_expiry). Only with a timeout set.
        # The applied value: a user-installed FastAPI SessionMiddleware ignores
        # ours, and the page must not log out before the server does.
        self._session_idle_timeout = (
            None if applied is None else timedelta(seconds=applied)
        )
        self._secure_session = secure_session
        self._expiry_screen = (
            applied is not None or self._session_absolute_timeout is not None
        )
        if self._expiry_screen:
            self.backend.register_response_cookie(app.server, self._deadline_cookie)
            # The script runs in the browser, so it needs the browser-facing
            # URL. Dash requires routes_pathname_prefix to end
            # requests_pathname_prefix; the part before it is what a proxy
            # strips (e.g. "/app"), and the OIDC routes sit right under it.
            cfg = app.config
            proxy_prefix = cfg.requests_pathname_prefix[
                : -len(cfg.routes_pathname_prefix)
            ]
            # Per-app inline script; Dash includes it in its CSP hashes.
            app._inline_scripts.append(page_script(proxy_prefix + logout_route))

        # Check that the login and callback rules have an <idp> placeholder
        if not re.findall(r"/<idp>(?=/|$)", login_route):
            raise Exception("The login route must contain a <idp> placeholder.")
        if not re.findall(r"/<idp>(?=/|$)", callback_route):
            raise Exception("The callback route must contain a <idp> placeholder.")

        if self.backend.is_async:
            login_view = self._login_request_async
            logout_view = self._logout_async
            callback_view = self._callback_async
        else:
            login_view = self.login_request
            logout_view = self.logout
            callback_view = self.callback

        self.backend.add_route(
            app.server, login_route, login_view, "oidc_login", ["GET"]
        )
        self.backend.add_route(
            app.server, logout_route, logout_view, "oidc_logout", ["GET"]
        )
        self.backend.add_route(
            app.server, callback_route, callback_view, "oidc_callback", ["GET"]
        )

    def _deadline_cookie(self, user: dict | None, cookies) -> str | None:
        return deadline_cookie_header(
            user,
            cookies,
            self._session_idle_timeout,
            self._session_absolute_timeout,
            secure=self._secure_session,
        )

    def _deny_callback(self):
        """Reject a callback with a plain ``401``.

        The expiry script reads the deadline cookie after each ``fetch``; a
        login redirect would make ``fetch`` follow it to the IdP and fail
        (CORS) first. Without a timeout, keep the inherited redirect.

        Returns:
            The rejection response.
        """
        if not self._expiry_screen:
            return super()._deny_callback()
        return "Login required", 401

    def register_provider(self, idp_name: str, **kwargs):
        """Register an OpenID Connect provider.

        :param idp_name: The name of the provider
        :param kwargs: Keyword arguments passed to OAuth.register.
            See https://docs.authlib.org/en/latest/client/flask.html for
            additional details.
            Typical keyword arguments for OIDC include:
            * client_id
            * client_secret
            * server_metadata_url
            * token_endpoint_auth_method
            * client_kwargs (defaults to {"scope": "openid email"})

        Raises:
            ValueError: if ``idp_name`` contains unsupported characters.
        """
        if not re.match(r"^[\w\-\. ]+$", idp_name):
            raise ValueError(
                "`idp_name` should only contain letters, numbers, hyphens, "
                "underscores, periods and spaces"
            )
        client_kwargs = kwargs.pop("client_kwargs", {})
        client_kwargs.setdefault("scope", "openid email")
        self.oauth.register(idp_name, client_kwargs=client_kwargs, **kwargs)

    def get_oauth_client(self, idp: str):
        """Get the OAuth client.

        Returns:
            The authlib OAuth client for the given idp.

        Raises:
            ValueError: if ``idp`` is not a registered provider.
        """
        if idp not in self.oauth._registry:
            raise ValueError(f"'{idp}' is not a valid registered idp")

        client: FlaskOAuth1App | FlaskOAuth2App | QuartOAuth2App = (
            self.oauth.create_client(idp)
        )
        return client

    def get_oauth_kwargs(self, idp: str):
        """Get the OAuth kwargs.

        Returns:
            The registration kwargs stored for the given idp.

        Raises:
            ValueError: if ``idp`` is not a registered provider.
        """
        if idp not in self.oauth._registry:
            raise ValueError(f"'{idp}' is not a valid registered idp")

        kwargs: dict = self.oauth._registry[idp][1]
        return kwargs

    def _resolve_idp(self, idp: str | None):
        """Resolve which idp to use for login.

        Shared by the sync and async login views so selection behavior
        cannot drift.

        Returns:
            ``(idp, None)`` when a provider could be determined, or
            ``(None, response)`` when the caller should return ``response``
            instead (idp-selection redirect or a 400).
        """
        if idp in self.oauth._registry:
            return idp, None
        # If only one provider is registered, we don't need to
        # ask the user to pick one, just use the one
        if len(self.oauth._registry) == 1:
            return next(iter(self.oauth._registry)), None
        # If there are several providers and a `idp_selection_route`
        # was provided, redirect to it.
        if self.idp_selection_route:
            return None, self.backend.redirect(self.idp_selection_route)
        return None, (
            "Several OAuth providers are registered. Please choose one.",
            400,
        )

    def _create_redirect_uri(self, idp: str):
        """Create the redirect uri based on callback endpoint and idp.

        Host and scheme come from the request scope only. Behind a proxy,
        configure the WSGI/ASGI server to populate them from forwarded headers
        (werkzeug ``ProxyFix`` / hypercorn ``--forwarded-allow-ips``) — the
        library must never trust a client-supplied ``X-Forwarded-Host`` to
        build the IdP ``redirect_uri`` (auth-code leak / open redirect).
        ``force_https_callback`` covers the scheme half of dash-auth#154.

        Returns:
            The fully-qualified OIDC callback redirect URI.
        """
        if self.force_https_callback:
            return self.backend.url_for(
                "oidc_callback", idp=idp, _external=True, _scheme="https"
            )
        return self.backend.url_for("oidc_callback", idp=idp, _external=True)

    def login_request(self, idp: str | None = None):
        """Start the login process.

        On the Quart path this returns a coroutine (both the route and the
        before-request hook await it); on Flask it returns the response.

        Returns:
            The authorize-redirect response, or a coroutine producing it on
            the Quart path.
        """
        # `idp` can be none here as login_request is called
        # without arguments in the before_request hook
        if self.backend.is_async:
            # Returns a coroutine; the async before-request hook / route awaits it.
            return self._login_request_async(idp)
        return self._start_login(idp)

    async def _login_request_async(self, idp: str | None = None):
        """Async login view shared by the Quart and FastAPI paths.

        Backend-agnostic: the backend supplies the (possibly request-injecting)
        authlib call and coerces the result to a framework response.

        Returns:
            The authorize-redirect response.
        """
        result = self._start_login(idp)
        if inspect.isawaitable(result):
            result = await result
        return self.backend.coerce_response(result)

    def _start_login(self, idp: str | None):
        """Login body shared by the sync and async views.

        Returns:
            The idp-selection response, or the backend's authorize-redirect
            (a coroutine on async backends, for the caller to await).
        """
        idp, response = self._resolve_idp(idp)
        if response is not None:
            return response
        oauth_kwargs = self.get_oauth_kwargs(idp)
        return self.backend.oauth_authorize_redirect(
            self.get_oauth_client(idp),
            self._create_redirect_uri(idp),
            **oauth_kwargs.get("authorize_redirect_kwargs", {}),
        )

    def logout(self):  # pylint: disable=C0116
        """Logout the user.

        Returns:
            The logged-out page content.
        """
        # The open socket's user is a handshake-time snapshot the cleared
        # session can't reach: retire it so the logout applies there too.
        close_authenticated_ws(self.request.cookies.get(WS_CLIENT_COOKIE))
        # Same for protected HTTP streams the session started: their user is
        # captured at dispatch, so mark the session id revoked for them to see.
        revoke_session_streams(self.app, self.session.get(SESSION_ID_KEY))
        self.session.clear()
        # Browser-facing link: the prefix the browser requests (e.g. "/app/"
        # under a mount), not the server-side routes prefix.
        base_url = self.app.config.requests_pathname_prefix
        page = (
            self.logout_page
            or f"""
        <div style="display: flex; flex-direction: column;
        gap: 0.75rem; padding: 3rem 5rem;">
            <div>Logged out successfully</div>
            <div><a href="{base_url}">Go back</a></div>
        </div>
        """
        )
        return page

    async def _logout_async(self):
        """Async logout view shared by the Quart and FastAPI paths.

        The body is sync; the backend coerces the HTML page to a framework
        response (passthrough on Quart, ``HTMLResponse`` on FastAPI).

        Returns:
            The logged-out page response.
        """
        return self.backend.coerce_response(self.logout())

    def callback(self, idp: str):  # pylint: disable=C0116
        """Handle the OIDC dance and post-login actions.

        Returns:
            The post-login redirect, or an error tuple on failure.
        """
        if idp not in self.oauth._registry:
            return _unknown_idp(idp)
        try:
            token = self._exchange_token(idp)
        except OAuthError as err:
            return _oauth_error(err)
        user = token.get("userinfo")
        self._stamp_login_time(user)
        return self.after_logged_in(user, idp, token)

    async def _callback_async(self, idp: str):
        """Async OIDC callback view shared by the Quart and FastAPI paths.

        Backend-agnostic: the backend supplies the (possibly request-injecting)
        token exchange and coerces every return through the single boundary.

        Returns:
            The post-login redirect, or an error response on failure.
        """
        if idp not in self.oauth._registry:
            return self.backend.coerce_response(_unknown_idp(idp))
        try:
            token = await self._exchange_token(idp)
        except OAuthError as err:
            return self.backend.coerce_response(_oauth_error(err))
        user = token.get("userinfo")
        self._stamp_login_time(user)
        return self.backend.coerce_response(self.after_logged_in(user, idp, token))

    def _exchange_token(self, idp: str):
        """Token exchange shared by the sync and async callback views.

        Returns:
            The token (a coroutine on async backends, for the caller to await).
        """
        oauth_kwargs = self.get_oauth_kwargs(idp)
        return self.backend.oauth_authorize_access_token(
            self.get_oauth_client(idp),
            **oauth_kwargs.get("authorize_token_kwargs", {}),
        )

    def after_logged_in(self, user: dict | None, idp: str, token: dict):
        """Run post-login actions after successful OIDC authentication.

        For example, allows passing custom attributes to the user session::

            class MyOIDCAuth(OIDCAuth):
                def after_logged_in(self, user, idp, token):
                    if user:
                        user["params"] = value1
                    return super().after_logged_in(user, idp, token)

        The IdP ``token`` (including any ``refresh_token``) is not stored: the
        session cookie is signed but not encrypted, so it is readable by the
        client. An override that needs the refresh token must keep it
        server-side (e.g. a store keyed by ``user["sub"]``).

        Returns:
            A redirect response to the app's base URL.
        """
        if user:
            if "_auth_time" not in user:  # already stamped by callback()
                self._stamp_login_time(user)
            self.session["user"] = user
            self.session["idp"] = idp
            ensure_session_id(self.session)
            if self.log_signins:
                logging.info("User %s is logging in.", user.get("email"))

        return self.backend.redirect(self.app.config.requests_pathname_prefix)

    def is_authorized(self):  # pylint: disable=C0116
        """Check whether the user is authenticated.

        Returns:
            True if the path is an OIDC route or a user is in the session.
        """
        if self._oidc_routes.test(self.backend.current_path()):
            return True
        if "user" not in self.session:
            return False
        # Sessions from before revocable ids (or from an after_logged_in
        # override that skips super()) get one here, so logout can revoke them.
        ensure_session_id(self.session)
        return True


# `idp` and the IdP error text are request-controlled and Flask/Quart render a
# returned str as text/html: escape them (reflected XSS).
def _unknown_idp(idp: str) -> tuple[str, int]:
    return f"'{escape(idp)}' is not a valid registered idp", 400


def _oauth_error(err: OAuthError) -> tuple[str, int]:
    return escape(str(err)), 401


def get_oauth(app: dash.Dash | None = None) -> "OAuth | QuartOAuth":
    """Retrieve the OAuth object.

    :param app: dash.Dash
        Dash app or None, if None the current app is used
        calling `dash.get_app()`

    Returns:
        The Flask or Quart OAuth integration registered on the app server.

    Raises:
        RuntimeError: if no OAuth object has been registered yet.
    """
    if app is None:
        app = dash.get_app()

    # Retrieval is symmetric with storage: each backend knows where its own
    # make_oauth stashed the registry (extensions vs server.state), so there's
    # no need to probe every framework's location here.
    oauth = detect_backend(app.server).get_oauth(app.server)
    if oauth is not None:
        return oauth

    raise RuntimeError(
        "OAuth object is not yet defined. `OIDCAuth(app, **kwargs)` needs "
        "to be run before `get_oauth` is called."
    )
