# Changelog
All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](http://keepachangelog.com/en/1.0.0/)
and this project adheres to [Semantic Versioning](http://semver.org/spec/v2.0.0.html).

## [2.1.0] - 2026-11-28

### Added
- `current_user()` returns the logged-in user, or `None`. Unlike reading `session["user"]`, it also works in WebSocket and streaming callbacks, where no session is readable
- `OIDCAuth(session_idle_timeout=...)`: an idle timeout (seconds or a `datetime.timedelta`) that ends the login after that long without a request. It behaves the same on Flask, Quart and FastAPI
- `session_absolute_timeout` parameter on `BasicAuth` and `OIDCAuth` (seconds or a `datetime.timedelta`): an absolute cap on a login session, measured from login and enforced on every HTTP request and WebSocket callback on all three backends. A session without a login timestamp (written before the setting was enabled) is treated as expired and re-challenged once. See "Session timeout" in `docs/oidc.md`
- Logged-out screen for `OIDCAuth` with a session timeout: an open page navigates to the logout route when its session ends (at the deadline, on the next callback, or on a refused WebSocket callback) instead of leaving callbacks failing. A JS-readable `dash_auth_deadline` cookie carries the deadline. Works on Flask, Quart and FastAPI

### Changed
- With `session_idle_timeout` or `session_absolute_timeout` set, `OIDCAuth` answers denied callback requests with a plain `401` instead of the login redirect. Page requests still redirect

## [2.0.0] - 2026-11-22

### Changed
- `authlib` is now an optional dependency, installed with the `oidc` extra (`pip install dash-auth-async[oidc]`), matching upstream `dash-auth`. `BasicAuth`-only installs no longer pull in authlib and its crypto stack. **Upgrade note:** OIDC users must add the `oidc` extra
- Using `OIDCAuth` or `get_oauth` without authlib installed now raises `ImportError` naming the `oidc` extra, instead of the opaque `'NoneType' object is not callable`
- Package metadata: a real description, `Changelog` and `Issues` project links, the `Framework :: AsyncIO` and `Framework :: FastAPI` classifiers, and an SPDX `license = "MIT"` expression (PEP 639; the build now needs `setuptools>=77`)
- The minimum Dash version is now 3 (`dash>=3`). Dash 2 was never covered by CI, whose lowest tested range is `>=3,<4`
- Added the `Framework :: Dash` classifier and search keywords (including `quart`, which has no trove classifier)
- Less work per request in the auth check: `OIDCAuth` builds its route map once instead of on every request, and the public-route lookup no longer builds an empty route map each time it runs
- `get_public_callbacks()` (internal, not exported) now returns a `frozenset` instead of a `list`

### Added
- `SECURITY.md` with the supported versions and how to report a vulnerability privately. 1.x receives security fixes until 2027-05-22 (as 1.4.x releases from the `1.x` branch), for apps that cannot drop Python 3.10 or add the `oidc` extra yet
- The package ships a `py.typed` marker (PEP 561), so type checkers use its inline type hints
- Python 3.15 support (classifier and CI test matrix)
- `Auth`, `Backend`, `FlaskBackend`, `QuartBackend`, `FastAPIBackend` and `get_url_base` can be imported from `dash_auth_async`. `Auth` was exported by upstream `dash-auth` but missing here; `Backend` is the class to subclass for a custom server. The old `dash_auth_async.<module>` import paths still work

### Removed
- `dash_auth_async/version.py`. `dash_auth_async.__version__` is unchanged but now read from the installed package metadata, so it can no longer drift from `pyproject.toml`. Import it from `dash_auth_async`, not `dash_auth_async.version`
- Python 3.10 support (end of life since October 2026). `requires-python` is now `>=3.11`
- **Breaking:** `OIDCAuth` no longer writes the IdP refresh token into `session["refresh_token"]` when the `offline_access` scope is requested. The session cookie is signed but not encrypted, so the token — a long-lived IdP credential that survives logout — was readable by anyone holding the cookie, and nothing in the library ever read it back. Code that relied on it must capture the token in an `after_logged_in` override and keep it server-side:

  ```python
  class MyOIDCAuth(OIDCAuth):
      def after_logged_in(self, user, idp, token):
          if user:
              token_store[user["sub"]] = token.get("refresh_token")  # server-side
          return super().after_logged_in(user, idp, token)
  ```

### Fixed
- Under a mount or proxy prefix (`requests_pathname_prefix="/app/"`), `OIDCAuth` now sends users back to `/app/` after login, and the logout page's "Go back" link points there too. Before, both used the server-side routes prefix (`/`), which sent users to the site root, outside the app
- `public_callback` now works with dict outputs and inputs (`output=dict(...)`, `inputs=dict(...)`). Before, it raised `AttributeError` when the module was imported, after Dash had already registered the callback

### Security
- A callback with a `pathname` input no longer runs without login just because that pathname is a public route. It now has to read only URL props (`pathname`, `search`, `hash`, `href`); Dash's own pages router keeps its `routing_callback_inputs`. The pathname must also match a public route after percent-decoding, so `/reports/2024%2Fsecret` no longer passes as the public `/reports/<id>`. A group-protected background routing callback now runs its group check on public pages too. **Upgrade note:** a custom routing callback with other inputs or state (e.g. `State("store", "data")`) now needs a login on public pages; make it public with `public_callback` if that is intended
- `protected_callback(..., background=True)` can no longer be started through Dash's MCP server or an `api_endpoint`. Both run the callback outside `/_dash-update-component`, where the group check lives, so any logged-in user could start a group-protected job. Such callbacks are now registered with `mcp_enabled=False`, and passing `api_endpoint` or `mcp_enabled=True` raises `ValueError`. **Upgrade note:** to expose a protected job to MCP or an API route, check the groups inside a separate, non-background callback
- FastAPI apps mounted under a prefix (a Starlette `Mount` or a `root_path`) now see the app-relative path in the auth check, the same path Dash uses. Before, the prefix stayed in the path, so the callback endpoint never matched: the group check for protected background callbacks was skipped, public routes and callbacks never matched, and OIDC login looped
- A catch-all public route (e.g. `add_public_routes(app, ["/<page>"])`) no longer makes every callback public. Public routes were also matched against the callback endpoint `/_dash-update-component`, so such a rule let anonymous users run any callback. Public routes now apply only to non-callback paths; callbacks are made public with `public_callback`
- A groups value stored as a single string (e.g. `groups_key="role"` with `role: "superadmin"`) is now treated as one group when no `groups_str_split` is set. Before, `list_groups` returned the bare string, so `check_groups`, `protected` and `protected_callback` matched substrings: `all_of=["admin"]` let `"superadmin"` or `"nonadmin"` through, and `one_of` compared single characters. **Upgrade note:** `list_groups` now always returns a list; code that relied on the bare string must index `[0]`. This intentionally differs from upstream `dash-auth`, which still has the bug
- Dropping Python 3.10 closes the `tornado` and `filelock` advisories that 1.3.6 left open on 3.10; every install now resolves `tornado>=6.6`

## [1.4.1] - 2026-11-20

### Fixed
- `OIDCAuth` logout now stops the protected streams the session started. A stream's user is captured when it starts, so clearing the session did not reach it: a page still open after logout (another tab, or a logout from elsewhere) kept receiving frames until the stream finished. Each logged-in session now carries a random id (`session["_sid"]`, minted at login, or on the next request for sessions from before this release); logout marks it revoked in the app's shared storage for 24 hours, and the protected stream checks it at most once a second, sending the `unauthenticated_output` and ending once it is set. If the check itself fails, the stream stops (fails closed); if writing the mark fails, logout still completes. WebSocket streams already ended on logout, which closes the socket

## [1.4.0] - 2026-11-19

### Added
- Support for Dash 4.5 streaming callbacks (`async def` callbacks that `yield`) in `protected_callback`, `public_callback` and `protected`. Before, `protected_callback` wrapped the generator in a plain function, so Dash did not register it as a stream and the request failed with a `500`. Both decorators now also return a function of the same kind they were given (coroutine, async generator or generator), so stacked decorators and direct calls keep working
- Group-protected streaming callbacks check the user who made the request, on every transport (inline HTTP, the shared-storage downlink, and the WebSocket). Dash consumes a stream outside the request, where the session cannot be read, so the user is captured while Dash dispatches the callback (a `custom_data` hook) and the group check runs with it when the stream starts. An allowed user receives every chunk; a denied user gets the fallback output as a stream frame, which is the only thing the browser reads on the shared-storage path

### Fixed
- Anonymous visitors on a public page now see `public_callback` streams in the browser when the app uses shared storage. The browser reads stream frames through a separate downlink request to `_dash-update-component` that names no callback, so the auth check could not match it to a public callback and returned `401`. Downlink and cancel requests now pass the auth check; Dash still ties each one to the page's signed token and refuses any other with `403`, so a page can only read its own streams
- FastAPI: streaming responses are no longer cut off (`incomplete chunked read`) as soon as they start. After passing the request body on, the auth middleware told the app the client had disconnected, so Starlette's `StreamingResponse` cancelled every stream, public or protected. The middleware now reports a disconnect only when the client actually disconnects
- Logged-in users no longer get a `401` for large callback requests on callbacks with `compress_payload`. The browser gzips those bodies and Dash inflates them, but the auth check parsed the raw bytes, saw no body and refused the request. It now inflates gzip bodies the same way Dash does, on Flask, Quart and FastAPI
- Cancelling a protected or streaming callback (or closing the page) now closes the wrapped generator straight away, so its `finally` cleanup runs at once instead of whenever the garbage collector gets to it

## [1.3.8] - 2026-11-18

### Fixed
- `protected_callback(..., background=True)` no longer denies every user. The group check ran inside the background job process, which has no session, so even users in the allowed groups always got the fallback output. The check now runs when the request arrives (on the start request and every poll), and a denied user gets the fallback without a job ever being started. Group-protected background callbacks are refused over the WebSocket, since Dash only sends background callbacks over HTTP
- A denied user's fallback output for a `protected_callback(..., background=True)` now handles pattern-matching (`ALL`/`ALLSMALLER`) and `allow_duplicate` outputs. Before, a wildcard output returned a `500` and an `allow_duplicate` output came back under the wrong property name

## [1.3.7] - 2026-11-11

### Fixed
- `Auth(app, backend=...)` now works for a server that is not Flask, Quart or FastAPI. The public-route helpers re-detected the backend from the server type on every call and raised `NotImplementedError` for a custom backend; the backend an `Auth` was constructed with is now remembered per server. `BasicAuth` and `OIDCAuth` accept and forward the `backend` argument

## [1.3.6] - 2026-11-10

### Security
- Bumped `authlib` to 1.9.5 and `joserfc`, `pyjwt`, `filelock`, `anyio`, `certifi`, `urllib3`, `virtualenv`, `werkzeug`, `opentelemetry-api`, `nbconvert`, `soupsieve`, `setuptools`, and `tornado` (all transitive) to versions patching open Dependabot advisories. The runtime `authlib` floor is raised to `>=1.9.1`, so installs can no longer resolve a vulnerable Authlib. `tornado>=6.6` is required on Python 3.11+; Python 3.10 stays on 6.5.x until it is dropped, so those tornado advisories remain open on 3.10
- Known open on Python 3.10: `filelock` 4.1.0 (the fixed 4.2.x line needs Python 3.11+)

## [1.3.5]

### Security
- Closed an authentication bypass in the routing-callback check. A callback request was treated as a (public) routing callback whenever its body *labelled* an input as `pathname` with a public-route value; Dash only validates the argument count, so any callback could be invoked unauthenticated by relabelling one input (the default public routes such as `/_dash-layout` served as the pass value whenever `public_routes` was configured). Which arguments are pathnames is now read from the registered callback definition, on both the HTTP and WebSocket paths. Inherited from upstream `dash-auth`
- Fixed a reflected XSS on the OIDC callback route (Flask and Quart). The `<idp>` path segment and the IdP's `error_description` query parameter were echoed unescaped in a `text/html` error response on a route that is necessarily public; both are now HTML-escaped. Inherited from upstream `dash-auth`
- Bounded the registry of pre-login WebSocket connections. It is keyed by the client-supplied `dac_client` cookie and entries were only removed on login, so an unauthenticated client handshaking with a fresh cookie value each time could grow it (and pin every socket object) without limit. The registry is now capped, evicting the oldest entry first, and ignores implausibly long ids
- `OIDCAuth` logout now closes the browser's open authenticated WebSocket. A socket's user is a snapshot taken at the handshake, so clearing the session over HTTP did not reach it and an already-open socket could keep running protected callbacks after logout. (The registry is per-process: with several worker processes only a socket served by the worker handling the logout is closed.)

### Fixed
- `BasicAuth` no longer raises a server error for passwords containing non-ASCII characters. The constant-time comparison was done on `str`, which `hmac.compare_digest` rejects for non-ASCII input — so any client could trigger a `500`, and a user whose password contained e.g. an umlaut could never log in. Credentials are now compared as UTF-8 bytes
- A callback request whose JSON body is not an object (a list, string or number) now fails closed as unauthorised instead of raising a server error
- FastAPI: a `SessionMiddleware` installed by the application *before* `BasicAuth(...)`/`OIDCAuth(...)` no longer makes every request fail with a `500`. It ended up inside the auth middleware, where the session it provides was unreadable; it is now hoisted to the outside of the middleware stack

## [1.3.4] - 2026-09-07

### Security
- Bumped `cryptography`, `h2`, `mcp`, `mistune`, `setuptools`, and `tornado` (all transitive) to versions patching Dependabot-flagged advisories. Added matching `constraint-dependencies` floors in `pyproject.toml` so a future lockfile regen can't drift back below the patched versions.

## [1.3.3] - 2026-06-24

### Security
- `OIDCAuth` no longer rewrites the callback host from the client-supplied `X-Forwarded-Host` header when building the IDP `redirect_uri`. An attacker could set that header to point the `redirect_uri` at a host they control, leaking the authorization code (or acting as an open-redirect / phishing primitive). The `redirect_uri` is now derived only from the host and scheme of the incoming request.

### Changed
- **Behavior change for proxied OIDC deployments.** Because `X-Forwarded-Host` is no longer trusted, apps behind a reverse proxy that rewrites the host must restore the public host at the transport layer (e.g. werkzeug `ProxyFix` on Flask, hypercorn `ProxyFixMiddleware` on Quart, or a proxy that overwrites the `Host` header on uvicorn). `force_https_callback` continues to cover the scheme. See the "Running behind a reverse proxy" section of the README.

## [1.3.2] - 2026-06-24

### Fixed
- `BasicAuth` credential checks now run in constant time even for unknown usernames, closing a timing side channel that allowed username enumeration
- Callback requests whose body is missing the `inputs` key now fail closed (treated as unauthorised) instead of raising a server error
- `public_callback` derives its callback id from the output spec (`create_callback_id`) rather than the function source text or a diff of Dash's process-global `GLOBAL_CALLBACK_MAP`. Re-registering the same output id (a second app in the same process, or repeated registration) added no new map key, so the diff came back empty and the callback was whitelisted as `None` — leaving the route unauthenticated over WebSocket

## [1.3.1] - 2026-06-19

### Fixed
- FastAPI page routes no longer return a `500` ("No active request in context") under Dash 4.3.0. Dash 4.3.0's middleware skips setting its request context for non-`_dash-` page routes; the FastAPI backend now backfills that context itself so page routes (and the catch-all `index()`) render correctly

## [1.3.0] - 2026-06-19

### Added
- FastAPI (async) backend support for `BasicAuth` and `OIDCAuth` — run on Starlette/ASGI with `Dash(__name__, backend="fastapi")`. Auth is enforced by pure-ASGI middleware, sessions use Starlette `SessionMiddleware`, and public routes/callbacks are stored on the app's `server.state`
- Authenticated WebSocket callbacks on the FastAPI backend: each `callback_request` is authorized via `Backend.ws_identity` and fails closed, while public callbacks still stream unauthenticated
- WebSocket authentication now reconnects on login. When a browser authenticates over HTTP, its stale pre-login WebSocket is retired so the renderer reconnects with the authenticated session — eliminating the "first click is dropped / only works on the second click" behaviour for callbacks invoked over a socket opened before login. Applies to both the FastAPI and Quart backends

### Changed
- The WebSocket `callback_map` is migrated lazily on the first `callback_request` rather than at `Auth(...)` construction, so a global `@callback` registered after `Auth(...)` is still picked up and a WebSocket-first client no longer hits an empty map

### Fixed
- The public-route helpers resolve the backend from `app.server` instead of a process-global fallback, keeping routing correct when several apps share a process
- `secure_session` is honoured through `setup_session`, and the FastAPI session lookup is hardened so it raises a clear error (rather than `KeyError`) under `python -O`
- FastAPI OIDC views annotate their request parameter so Starlette injects the request, and the ASGI body-replay emits `http.disconnect` once the cached body is consumed

## [1.2.1] - 2026-06-17

### Fixed
- `BasicAuth` now returns a `401` login response instead of a `500` server error when the `Authorization` header is missing or malformed
- `BasicAuth` password verification uses a constant-time comparison, removing a timing side channel during credential checks

## [1.2.0] - 2026-06-16

### Added
- Authenticated WebSocket callbacks on the Quart backend: the global `websocket_message` hook authorizes every `callback_request` and fails closed, closing the prior unauthenticated-callback bypass
- `Auth.authorize_ws()` — session-based authorization decision for WebSocket callbacks
- `enable_ws_auth` and a context-copying executor that propagates the authenticated user into Dash's callback worker threads
- Feature overview matrix in the README comparing `dash-auth-async` with upstream `dash-auth`

### Fixed
- `protected_callback` no longer strips async callbacks to plain functions, so coroutine callbacks stay async through protection and are awaited by Dash
- Group gating resolves the caller via `_current_user`, so it fails closed over WebSocket where no request-context session is available

## [1.1.0] - 2026-06-13

### Added
- Async Quart backend support for both `BasicAuth` and `OIDCAuth` — use `Dash(__name__, backend="quart")` to run on the async Quart server
- `quart_client` module: Quart-native OAuth integration built on authlib's async mixins (`AsyncOAuth2Mixin`, `AsyncOpenIDMixin`)
- Backend abstraction layer (`FlaskBackend`, `QuartBackend`) with automatic detection via `detect_backend()`
- `httpx` dependency added to the `quart` optional extra for async HTTP in the OAuth flow
- CI matrix splits for testing Dash 4.x with and without async backends

### Changed
- `OIDCAuth` internals refactored to use framework-agnostic `backend.url_for()` and `backend.redirect()` instead of importing Flask directly

### Fixed
- Handle `TestRunner` lacking `_app` attribute on Dash < 4.2.0

## [1.0.0] - 2026-06-11

> First release as `dash-auth-async`, forked from [plotly/dash-auth](https://github.com/plotly/dash-auth) at v2.3.0.

### Added
- GitHub Actions CI with matrix testing across Python 3.10–3.13 and Dash 3.x / 4.x
- `LICENSE` file (MIT, covering both Plotly's original work and fork contributions)

### Changed
- Package renamed to `dash-auth-async`
- Migrated packaging from `setup.py` to `pyproject.toml`
- Raised minimum Python version to 3.10
- Switched type checker from mypy to [ty](https://github.com/astral-sh/ty)

### Fixed
- Fix public routes being protected when passing `url_base_pathname` or `routes_pathname_prefix` to app
- Fix OIDC redirects after login and logout when passing `url_base_pathname` or `routes_pathname_prefix` to app
- Fix `get_url_base` using `requests_pathname_prefix` (client-side) instead of `routes_pathname_prefix` (server-side) as fallback
- Fix type errors reported by ty in `basic_auth.py` and `oidc_auth.py`

---

## History inherited from [plotly/dash-auth](https://github.com/plotly/dash-auth)

## [2.3.0] - 2024-03-18
### Added
- OIDCAuth allows to authenticate via OIDC
- BasicAuth saves the current user in the session
- Ability to define user groups in BasicAuth
- Group-based permission and protection functions

## [2.2.1] - 2024-03-01
### Fixed
- Fix when looking for callback inputs that are not in the right format when checking for whitelisted routes

## [2.2.0] - 2024-02-05
### Added
- Possibility to whitelist routes with the `add_public_routes` utility function, the routes should follow Flask route syntax
- NOTE: If you are using server-side callbacks on your public routes, you should use dash_auth's new `public_callback` rather than the default Dash callback

## [2.1.0] - 2024-01-24
### Changed
- Uses flask `before_request` to protect all endpoints rather than protecting routes present at instantiation time
- Allows user to use user-defined authorization python function instead of a dictionary/list of usernames and passwords
- Raise minimum Python version to 3.8, dropping support for 3.6 and 3.7

## [2.0.0] - 2023-03-10
### Removed
Removed obsolete `PlotlyAuth`. `dash-auth` is now just responsible for `BasicAuth`.
Drop Python 2 support. Minimum Python version is now 3.6.

## [1.4.1] - 2019-10-04
### Fixed
Fixed a bug with PlotlyAuth not properly converting user data to json

## [1.4.0] - 2019-09-02
### Changed
Updated to require dash 1.x - this did not affect the API of this package at all, but usage examples and tests were adapted for the dash API changes.

## [1.3.2] - 2018-12-18
### Change
Changed basic-auth to use a dictionary of valid credentials, rather than lists.
This ensures only one valid password per user, and credential checks are faster.

## [1.3.1] - 2018-12-05
### Changed
Changed the deprecation notice to only 2 repos (`dash-basic-auth` and `dash-enterprise-auth`).
The oauth abstraction can still be used with dash-auth.

## [1.3.0] - 2018-12-04

Add integrations with Dash Deployment Server 2.6. [#75](https://github.com/plotly/dash-auth/pull/75)
This version works on both 2.5 and 2.6.

dash-auth will be split into 2 repositories:

- `dash-basic-auth` -> basic_auth
- `dash-enterprise-auth` -> Dash Deployment Server integration, replace PlotlyAuth.

### Added
- Pending deprecation notice for PlotlyAuth.

### Changed
- Logout button changed to a `dcc.LogoutButton` if app is on Dash Deployment Server 2.6
- `get_username` from request headers if app is on Dash Deployment Server 2.6
- Disabled authentication if app is on Dash Deployment Server>=2.6, authentication is now performed on the Dash Deployment Server for all deployed apps.

### Fixed
- Fixed logout invalidation url and put in a try/catch so the token is still cleared from the cookies after an error.

## [1.2.0] - 2018-10-11
### Fixed
- Kerberos tickets can be retrieved from a Dash Deployment Server and used
to perform multi-hop authentication. [#64](https://github.com/plotly/dash-auth/pull/64)

## [1.1.4] - 2018-09-11
### Fixed
- Token invalidation from self signed on-prem. [#56](https://github.com/plotly/dash-auth/pull/56)
- Logout button redirect to app url. [#56](https://github.com/plotly/dash-auth/pull/56)
- Cookie clear use `requests_pathname_prefix`. [#56](https://github.com/plotly/dash-auth/pull/56)

## [1.1.3] - 2018-09-12
### Fixed
- Detect requests coming from orca pdf generation and disable unsupported secure cookies. [#60](https://github.com/plotly/dash-auth/pull/60)

## [1.1.2] - 2018-08-15
### Fixed
- Remove trailing slash from the cookie path.

## [1.1.1] - 2018-08-14
### Fixed
- Cookies path take `requests_pathname_prefix` instead of `routes`. [#54](https://github.com/plotly/dash-auth/pull/54)
- Ensure failed cookie unsign clear the cookies.

## [1.1.0] - 2018-08-10
### Added
- Added `get_username` to `PlotlyAuth`, signed cookie stored in `USERNAME_COOKIE`.
- Added `get_user_data` to `PlotlyAuth`, custom cookie that can contains any json data for the user.
- Added `logout` to `PlotlyAuth`, helper method to remove the auth cookies and invalidate the token.
- Added `create_logout_button` which create a dash logout button that will logout on click to be inserted in the layout.

## [1.0.2] - 2018-05-31
### Fixed
- Use update_or_create for OAuth app creation when available, to avoid
  race condition.

## [1.0.1] - 2018-05-02
### Fixed
- Handle the case where more than one OAuth app exists in streambed.

## [1.0.0] - 2018-04-11
### Added
- `PlotlyAuth` now supports "secret" authentication using the `share_key`
parameter.

### Changed
- All `Auth` subclasses must now implement `index_auth_wrapper()`. See
`basic_auth.py` for an example that preserves the existing behaviour.

## [0.1.0] - 2018-03-27
### Added
- `PlotlyAuth` now supports multiple URLs. Supply a localhost URL and a remote
URL in order to test your Plotly login on your local machine while keeping
the login screen available in your deployed app. Usage:
```
dash_auth.PlotlyAuth(app, 'my-app', 'private', [
    'https://my-deployed-dash-app.com',
    'http://localhost:8050'
])
```
See https://github.com/plotly/dash-auth/pull/29

### Fixed
- `PlotlyAuth` is now stateless. This allows `PlotlyAuth` to be
used in Dash Apps that are deployed with multiple workers.
See https://github.com/plotly/dash-auth/pull/32

## [0.0.11] - 2018-02-01
### Added
- Added logging on request failure for the `PlotlyAuth` handler
- Added retry logic for the `PlotlyAuth` handler

## [0.0.10] - 2017-10-05
### Fixed
- The oauth redirect URL is now trailing-backslash insensitive

## [0.0.9] - 2017-10-02
### Fixed
- Allow the version to be imported with `dash_auth.__version__`

## [0.0.8] - 2017-09-26
### Fixed
- Wrap string responses in a `flask.Response` so that cookies can be added to it

## [0.0.7] - 2017-09-19
### Fixed
- Fixed authentication with path based routing with dash==0.18.3
### Added
- Add path and secure attributes to the plotly auth cookies for `PlotlyAuth`
### Removed
- No longer implicitly saves `localhost:8050` as a valid oauth redirect URL for `PlotlyAuth`

## [0.0.6] - 2017-09-05
### Fixed
- Path-based routing with Plotly auth for apps where `app.config.requests_pathname_prefix` is not `/` now works

## [0.0.5] - 2017-08-22
### Added
- Python 3 support for Basic Auth

## [0.0.4] - 2017-08-17
### Added
- Integration and continuous integration tests
- Python 3 support for Plotly Auth

## [0.0.4rc7] - 2017-08-09
First stable Python 2 release
