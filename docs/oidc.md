# OIDC Authentication

OIDC needs authlib, shipped as the `oidc` extra:

```bash
pip install dash-auth-async[oidc]
```

To add authentication with OpenID Connect, you will first need to set up an OpenID Connect provider (IDP).
This typically requires creating
* An application in your IDP
* Defining the redirect URI for your application, for testing locally you can use http://localhost:8050/oidc/callback
* A client ID and secret for the application

Once you have set up your IDP, you can add it to your Dash app as follows:

```python
from dash import Dash
from dash_auth_async import OIDCAuth

app = Dash(__name__)

auth = OIDCAuth(app, secret_key="aStaticSecretKey!")
auth.register_provider(
    "idp",
    token_endpoint_auth_method="client_secret_post",
    # Replace the below values with your own
    # NOTE: Do not hardcode your client secret!
    client_id="<my-client-id>",
    client_secret="<my-client-secret>",
    server_metadata_url="<my-idp-.well-known-configuration>",
)
```

Once this is done, connecting to your app will automatically redirect to the IDP login page.

## Session timeout

Pass `session_idle_timeout` (seconds or a `datetime.timedelta`) to log users out after a period of inactivity:

```python
auth = OIDCAuth(app, secret_key="aStaticSecretKey!", session_idle_timeout=30 * 60)
```

The timeout restarts with every HTTP request, on Flask, Quart and FastAPI alike. It ends
only the app's session: the user is still logged in at the IdP, so the next visit
may sign them straight back in. Already-open WebSocket connections are not closed
when the session expires. On FastAPI, if you installed your own `SessionMiddleware`,
set `max_age` on it instead (`session_idle_timeout` is then ignored with a warning).

> **⚠️ "Idle" means no HTTP requests, not no user activity.** The timeout is measured
> from the last request that reached the server, so anything the page does by itself
> counts as activity:
>
> - **`dcc.Interval` shorter than the timeout:** every tick fires a callback request
>   and restarts the timer, so an abandoned tab with a 10 s interval **never** times out.
> - **`dcc.Interval` longer than the timeout:** the session expires between ticks, and
>   the page switches to the logged-out screen (see below) at that moment.
> - **WebSocket callbacks** (`websocket=True`) don't restart the timer, because no cookie
>   is written over a WebSocket. A user who only triggers WebSocket callbacks times out
>   while active.
>
> To log out on real inactivity (no mouse or keyboard input), track it in the browser,
> e.g. a clientside callback that redirects to the logout route, and pause intervals
> while the user is idle. Set `session_absolute_timeout` as a hard upper bound either way.

Pass `session_absolute_timeout` to also cap the total length of a login, however active the
user is: once that much time has passed since login, the session is rejected on every
request (and on WebSocket callbacks) and the user is sent back to the IDP.

```python
from datetime import timedelta

auth = OIDCAuth(app, secret_key="aStaticSecretKey!", session_absolute_timeout=timedelta(hours=8))
```

Both accept seconds or a `timedelta`, and must be positive. The two combine: `session_idle_timeout` ends sessions that stop sending requests,
`session_absolute_timeout` limits how long a stolen cookie stays useful. Sessions that predate `session_absolute_timeout` carry no
login time and are re-challenged once. The login time is stamped on the IdP `user` dict
before `after_logged_in` runs; an override that stores a *different* dict as
`session["user"]` must copy its `_auth_time` key. `BasicAuth` accepts
`session_absolute_timeout` too, but the browser re-sends the credentials on every request and so
renews the session each time — there it only bounds how long an open WebSocket keeps
working without a fresh HTTP request.

### When the session ends

With either timeout set, an open page doesn't keep failing callbacks after its session
ends: it navigates to the logout route (`/oidc/logout`, the page rendered by
`logout_page`; see [Custom logout page](#custom-logout-page)). Behind a proxy that
strips a path prefix (`requests_pathname_prefix="/app/"`), it navigates to
`/app/oidc/logout`. This happens:

- **at the deadline**, even if the page sends no requests. Every response for a
  logged-in user sets a `dash_auth_deadline` cookie holding the server time and the
  session deadline (the earlier of the two timeouts); a script added to the page arms a
  timer to it. Activity in another tab extends the shared deadline, and the timer
  re-reads the cookie before acting.
- **on the next callback** when the session ended early (logout in another tab, a
  server-side reset). Denied callback requests get a plain `401` instead of the login
  redirect, and that response deletes the cookie.
- **on a refused WebSocket callback** (close code `4401`).

The cookie holds only the two timestamps, so it is readable by JavaScript by design.
The script is added through Dash's inline scripts, so it is covered by
`app.csp_hashes()` if you use a Content Security Policy. Without a timeout none of this
is installed and denied callbacks keep the login redirect.

## Custom logout page

Visiting the logout route clears the session and shows a page. By default that is a
"Logged out successfully" message with a link back to the app. There are three ways to
change it, from simplest to most flexible.

**1. Your own HTML** with `logout_page`:

```python
auth = OIDCAuth(
    app,
    secret_key="aStaticSecretKey!",
    logout_page="""
        <h1>You are signed out</h1>
        <a href="/">Sign in again</a>
    """,
)
```

**2. A full response** with `logout_page`, to set the status, headers or cookies. Use
your backend's own response class: `flask.Response`, `quart.Response`, or a Starlette
response such as `HTMLResponse` on FastAPI.

```python
from flask import Response

auth = OIDCAuth(
    app,
    secret_key="aStaticSecretKey!",
    logout_page=Response(
        "<h1>You are signed out</h1>",
        mimetype="text/html",
        headers={"Clear-Site-Data": '"cache"'},
    ),
)
```

`logout_page` is a single value served for every logout. For a page that depends on the
request or the user, use option 3.

**3. Override `logout()`** in a subclass. Call `super().logout()` first: it clears the
session and closes the user's open WebSocket and streaming callbacks. Read anything you
need from the session *before* that call.

```python
from flask import redirect

class MyOIDCAuth(OIDCAuth):
    def logout(self):
        super().logout()
        return redirect("https://example.com/goodbye")
```

On Quart and FastAPI, `logout()` stays a plain `def`; return a string or your backend's
response class.

**Moving the route.** `logout_route` (default `/oidc/logout`) sets where the logout
page lives. Point your logout links at it. The [session timeout](#session-timeout)
screen follows it automatically.

```python
auth = OIDCAuth(app, secret_key="aStaticSecretKey!", logout_route="/signed-out")
```

Like the other OIDC routes, `logout_route` lives at the server root, not under
`url_base_pathname`.

## Running behind a reverse proxy

> **Behavior change.** Earlier versions rewrote the OIDC callback host from the
> client-supplied `X-Forwarded-Host` header. That header trust was **removed** — an
> attacker could set it to steer the `redirect_uri` handed to your IDP (auth-code leak /
> open redirect). The `redirect_uri` is now built **only** from the host and scheme of
> the incoming request.

The consequence: behind a proxy that terminates TLS or rewrites the host, the
`redirect_uri` comes out as `http://localhost:8050/...` and your IDP rejects it. To get
the real public host and scheme back, **restore it at the transport layer** — where the
trust can be bounded to your actual proxy, instead of trusting any client.

Two separate things to restore: **scheme** (http→https) and **host**. Most app servers
forward the scheme but **not** the host — `--forwarded-allow-ips` / `--proxy-headers`
only governs `X-Forwarded-Proto`/`-For`, never the host. So:

* **Scheme:** set `force_https_callback=True` on `OIDCAuth` (or pass the name of an env
  var that, when present, enables it). This covers the http→https half on every backend.
* **Host:** add proxy middleware that honours `X-Forwarded-Host`, sized to your real
  proxy-chain length:

| Backend | Server(s) | How to restore the host |
|---|---|---|
| **Flask** | gunicorn, waitress, mod_wsgi, … | `werkzeug` `ProxyFix` on the WSGI app (server-independent — gunicorn alone won't do the host) |
| **Quart** | hypercorn | `ProxyFixMiddleware(mode="modern", trusted_hops=N)` — restores host and scheme |
| **Quart / FastAPI** | uvicorn | uvicorn `--proxy-headers` does scheme only; add an `X-Forwarded-Host` ASGI middleware or have the proxy rewrite the `Host` header |

**Flask** (WSGI — gunicorn, waitress, …):

```python
from werkzeug.middleware.proxy_fix import ProxyFix

# Counts MUST equal your real proxy-chain length — setting them higher than the
# actual chain (or enabling this with no proxy) re-opens the spoofing hole.
app.server.wsgi_app = ProxyFix(app.server.wsgi_app, x_for=1, x_proto=1, x_host=1)
```

**Quart** (served by hypercorn) — wrap the ASGI app:

```python
from hypercorn.middleware import ProxyFixMiddleware

# trusted_hops MUST equal your real proxy-chain length (see warning below).
app.server.asgi_app = ProxyFixMiddleware(app.server.asgi_app, mode="modern", trusted_hops=1)
```

**FastAPI / Quart on uvicorn:** uvicorn restores the scheme (`--proxy-headers
--forwarded-allow-ips=...`) but **not** the host. Either have your proxy overwrite the
`Host` header with the public host, or add a small trusted ASGI middleware that copies
`X-Forwarded-Host` onto the `host` header — same `trusted_hops` discipline as above.

> ⚠️ Only restore proxy-header trust when a real proxy sets those headers, and set the
> hop counts to the actual chain length. A trusted-host middleware in front of *no*
> proxy lets a client spoof the host again — which is exactly the trust that was removed.

## Multiple OIDC Providers

For multiple OIDC providers, you can use `register_provider` to add new ones after the OIDCAuth has been instantiated.

```python
from dash import Dash, html
from dash_auth_async import OIDCAuth
from flask import request, redirect, url_for

app = Dash(__name__)

app.layout = html.Div([
    html.Div("Hello world!"),
    html.A("Logout", href="/oidc/logout"),
])

auth = OIDCAuth(
    app,
    secret_key="aStaticSecretKey!",
    # Set the route at which the user will select the IDP they wish to login with
    idp_selection_route="/login",
)
auth.register_provider(
    "IDP 1",
    token_endpoint_auth_method="client_secret_post",
    client_id="<my-client-id>",
    client_secret="<my-client-secret>",
    server_metadata_url="<my-idp-.well-known-configuration>",
)
auth.register_provider(
    "IDP 2",
    token_endpoint_auth_method="client_secret_post",
    client_id="<my-client-id2>",
    client_secret="<my-client-secret2>",
    server_metadata_url="<my-idp2-.well-known-configuration>",
)

@app.server.route("/login", methods=["GET", "POST"])
def login_handler():
    if request.method == "POST":
        idp = request.form.get("idp")
    else:
        idp = request.args.get("idp")

    if idp is not None:
        return redirect(url_for("oidc_login", idp=idp))

    return """<div>
        <form>
            <div>How do you wish to sign in:</div>
            <select name="idp">
                <option value="IDP 1">IDP 1</option>
                <option value="IDP 2">IDP 2</option>
            </select>
            <input type="submit" value="Login">
        </form>
    </div>"""


if __name__ == "__main__":
    app.run(debug=True)
```
