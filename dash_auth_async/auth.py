"""Framework-agnostic authentication base class for Dash."""

import time
from abc import ABC, abstractmethod
from datetime import timedelta
from urllib.parse import unquote

from dash import Dash

# Dash's pre-setup callback registry; no public API equivalent exists.
from dash._callback import GLOBAL_CALLBACK_MAP  # noqa: PLC2701

# dcc.Location's URL props: a routing callback may read only these.
_LOCATION_PROPS = frozenset({"pathname", "search", "hash", "href"})
# Dash's pages router (dash.py: Output(_ID_CONTENT, ...), Output(_ID_STORE, ...)).
# Its extra inputs are app.routing_callback_inputs, passed to page layouts only.
_PAGES_ROUTER_OUTPUT = ".._pages_content.children..._pages_store.data.."

from .backends import (
    Backend,
    detect_backend,
    register_backend,
    set_active_backend,
)
from .group_protection import dispatch_gate_response, refuses_ws
from .public_routes import (
    add_public_routes,
    get_public_callbacks,
    get_public_routes,
    get_url_base,
)
from .websocket_auth import enable_ws_auth

Duration = int | float | timedelta


def as_timedelta(value: Duration | None, name: str) -> timedelta | None:
    """Normalise a duration given as seconds or a ``timedelta``.

    Returns:
        The duration as a ``timedelta``, or ``None`` when unset.

    Raises:
        ValueError: if the duration is not positive (every session would be
            born expired, looping users through login).
    """
    if value is None:
        return None
    delta = value if isinstance(value, timedelta) else timedelta(seconds=value)
    if delta <= timedelta(0):
        raise ValueError(f"{name} must be positive, got {value!r}")
    return delta


class Auth(ABC):
    """Base class holding the framework-agnostic auth decision logic."""

    def __init__(
        self,
        app: Dash,
        public_routes: list | None = None,
        backend: Backend | None = None,
        session_absolute_timeout: Duration | None = None,
        **obsolete,
    ):
        """Auth base class for authentication in Dash.

        :param app: Dash app
        :param public_routes: list of public routes, routes should follow the
            Flask route syntax
        :param backend: framework adapter to use. ``None`` (default) detects it
            from the server type; pass a custom ``Backend`` for a server that
            is not Flask, Quart or FastAPI.
        :param session_absolute_timeout: absolute lifetime of a login session, in
            seconds or as a ``timedelta``. When set,
            a session whose login is older than this is rejected on every
            request and the user must re-authenticate. ``None`` (default) means
            no expiry. Requires a configured session (``secret_key``). The
            login time is read from ``session["user"]["_auth_time"]``; a
            subclass that writes the session user itself must set it.

        Raises:
            TypeError: if any deprecated/unexpected keyword argument is passed.
        """
        # Deprecated arguments
        if obsolete:
            raise TypeError(f"Auth got unexpected keyword arguments: {list(obsolete)}")

        self.app = app
        self._session_absolute_timeout = as_timedelta(
            session_absolute_timeout, "session_absolute_timeout"
        )
        self.backend = backend if backend is not None else detect_backend(app.server)
        register_backend(app.server, self.backend)
        set_active_backend(self.backend)
        self._protect()
        if public_routes is not None:
            add_public_routes(app, public_routes)
        enable_ws_auth(self, app)

    @property
    def request(self):
        """The active backend's request proxy.

        Returns:
            The framework-specific request object for the current request.
        """
        return self.backend.request

    @property
    def session(self):
        """The active backend's session proxy.

        Returns:
            The framework-specific session mapping for the current request.
        """
        return self.backend.session

    def _callback_path(self) -> str:
        """Path of Dash's callback route, including any URL base prefix.

        Returns:
            The fully-qualified ``_dash-update-component`` path.
        """
        url_base = get_url_base(self.app)
        return f"{url_base.rstrip('/')}/_dash-update-component"

    def _protect(self):
        """Add a before_request authentication check on all routes.

        The authentication check will pass if either
            * The endpoint is marked as public via `add_public_routes`
            * The request is authorised by `Auth.is_authorised`
        """
        self.backend.register_auth_hook(
            self.app.server,
            lambda path: path == self._callback_path(),
            self._authorize,
        )

    def _authorize(self, path: str, body: dict | None):
        """Decide whether a request may proceed.

        Pure decision logic shared by all backends: receives the request
        path and the parsed JSON body (only provided for the Dash callback
        route).

        Returns:
            None to allow the request, or a login response to reject it.
        """
        # Drop an expired session user so the grant below re-challenges it
        # (and the cleared session re-saves, dropping the stale cookie).
        if self._session_absolute_timeout is not None:
            try:
                if self._is_expired(self.session.get("user")):
                    self.session.pop("user", None)
            except RuntimeError:
                pass  # no session configured -> no session user to expire

        is_callback = path == self._callback_path()
        if is_callback:
            # Treat a missing, unparseable or non-object body (valid JSON
            # that is a list/string/number) as unauthorised rather than
            # crashing with AttributeError/KeyError → 500.
            if not body or not isinstance(body, dict):
                return self._deny_callback()

            # Public callbacks pass, and so do multiplexed stream downlink/cancel
            # requests: they carry no output to check, Dash binds them to this
            # page's signed endId (403 otherwise), and frames reach that topic
            # only from uplinks that already passed this check -- so anonymous
            # pages can read their public streams without exposing anyone else's.
            public_callbacks = get_public_callbacks(self.app)
            if body.get("output") in public_callbacks or _is_stream_transport(body):
                return None

            # A routing callback on a public pathname needs no login, but a
            # group-protected background one still runs its dispatch gate.
            if self._is_public_routing_callback(body):
                return dispatch_gate_response(self.app, body)

        # Public routes apply to non-callback paths only: a catch-all rule
        # like "/<page>" would otherwise match the callback endpoint itself
        # and make every callback public.
        is_public_path = not is_callback and get_public_routes(self.app).test(path)
        if is_public_path or self.is_authorized():
            # Group-protected background callbacks are gated here, not in
            # their job process (which has no session to read).
            return dispatch_gate_response(self.app, body) if is_callback else None

        # Otherwise, ask the user to log in
        return self._deny_callback() if is_callback else self.login_request()

    def authorize_ws(self, payload: dict | None, user: dict | None) -> bool:
        """Decide whether a WebSocket callback_request may run.

        Mirrors ``_authorize``'s public checks but, because there is no
        ``request`` context over a WebSocket, treats the presence of an
        authenticated session user as proof of login (the session cookie sent
        at the handshake already proves it).

        :param payload: the callback payload (same shape as the HTTP
            ``_dash-update-component`` body: ``output``, ``inputs``, ...)
        :param user: ``session["user"]`` or ``None``

        Returns:
            True to allow the callback, False to reject the connection.
        """
        payload = payload or {}
        # A group-protected background callback's job is registered ungated
        # (its gate runs in _authorize, over HTTP). The renderer never sends
        # background callbacks over the socket, so refuse them here -- before
        # any public check -- rather than run the job without the group check.
        if refuses_ws(self.app, payload.get("output")):
            return False

        if payload.get("output") in get_public_callbacks(self.app):
            return True

        if self._is_public_routing_callback(payload):
            return True

        return user is not None and not self._is_expired(user)

    def _deny_callback(self):
        """Response for a callback request that needs a login.

        Defaults to ``login_request()``; ``OIDCAuth`` overrides it, since a
        callback ``fetch`` can't follow its redirect to the IdP.

        Returns:
            The rejection response.
        """
        return self.login_request()

    def _stamp_login_time(self, user: dict | None) -> None:
        """Record the login time on ``user`` for the ``session_absolute_timeout`` check.

        Only when a lifetime is set: an unconditional key would change the
        ``session["user"]`` apps read (and diverge from upstream dash-auth).
        """
        # Always overwrites, so an IdP claim named ``_auth_time`` can't pin a
        # session's age.
        if user and self._session_absolute_timeout is not None:
            user["_auth_time"] = time.time()

    def _is_expired(self, user: dict | None) -> bool:
        """Whether a session user has outlived ``session_absolute_timeout``.

        Pure check, no I/O. Returns ``False`` when no lifetime is configured or
        there is no user. A user without a usable ``_auth_time`` login stamp
        counts as expired (fail closed): its age cannot be bounded, so a
        session written before the lifetime was configured is re-challenged
        once rather than living forever.

        :param user: ``session["user"]`` or ``None``.

        Returns:
            True if the absolute session lifetime has elapsed since login.
        """
        if self._session_absolute_timeout is None or not user:
            return False
        auth_time = user.get("_auth_time")
        if not isinstance(auth_time, (int, float)):
            return True
        return (
            time.time() - auth_time
        ) > self._session_absolute_timeout.total_seconds()

    def _is_public_routing_callback(self, body: dict) -> bool:
        """Whether ``body`` invokes a routing callback on a public pathname.

        Which arguments are pathnames is read from the *registered* callback,
        never from the request: the body's own ``property`` labels are
        client-controlled, and Dash only validates the argument count. Trusting
        them let any callback be invoked unauthenticated by relabelling one
        input as ``pathname`` with a public-route value.

        Only callbacks that read nothing but URL props count (Dash's pages
        router excepted, see ``_PAGES_ROUTER_OUTPUT``): any other input would
        let an anonymous caller drive the callback through it.

        Returns:
            True if the callback declares pathname inputs, reads only URL props,
            and every pathname value matches a public route both raw and
            percent-decoded (Dash's pages router renders the decoded one).
        """
        output = body.get("output")
        if not isinstance(output, str):
            return False
        # Callbacks sit in Dash's global map until its first-request setup
        # migrates them onto the app, which may not have run yet.
        spec = self.app.callback_map.get(output) or GLOBAL_CALLBACK_MAP.get(output)
        if not spec:
            return False
        if output != _PAGES_ROUTER_OUTPUT and any(
            dep.get("property") not in _LOCATION_PROPS
            for dep in (*spec["inputs"], *spec.get("state", ()))
        ):
            return False

        # Dash builds the callback arguments positionally from inputs + state,
        # so index the same flat list to see exactly what the callback receives.
        inputs, state = body.get("inputs"), body.get("state")
        args = [
            *(inputs if isinstance(inputs, list) else []),
            *(state if isinstance(state, list) else []),
        ]
        pathnames = [
            args[i].get("value")
            if i < len(args) and isinstance(args[i], dict)
            else None
            for i, dep in enumerate(spec["inputs"])
            if dep.get("property") == "pathname"
        ]
        public_routes = get_public_routes(self.app)
        return bool(pathnames) and all(
            isinstance(p, str)
            and p
            and public_routes.test(p)
            and public_routes.test(unquote(p))
            for p in pathnames
        )

    @abstractmethod
    def is_authorized(self):
        """Return whether the current request is authenticated."""

    @abstractmethod
    def login_request(self):
        """Return the response that challenges an unauthenticated client."""


def _is_stream_transport(body: dict) -> bool:
    """Whether ``body`` is a Dash stream downlink poll or cancel, not a callback.

    Mirrors how Dash dispatches them (``body.get(...) is not None``, checked
    before any callback): a null value is not stream transport to Dash, so it
    must not be to us either.

    Returns:
        True for ``streamDownlink``/``streamCancel`` bodies without an ``output``.
    """
    return "output" not in body and (
        body.get("streamDownlink") is not None or body.get("streamCancel") is not None
    )
