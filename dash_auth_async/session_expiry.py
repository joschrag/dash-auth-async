"""Show the logout page when a session expires, instead of failing callbacks.

The server can't push to the browser, so it tells it the deadline instead: every
response for a logged-in user carries a JS-readable cookie with the server time
and the session deadline (the earlier of the idle and absolute timeouts). A
small script injected into the page arms a timer to that deadline and, when it
passes, sends the browser to the logout route. A session that ends early
(logout in another tab, a server-side reset) is caught on the next request:
that response deletes the cookie, which the script checks after every
``fetch``. Denied callbacks therefore get a plain ``401`` rather than the login
redirect, which ``fetch`` would follow to the IdP and fail on (CORS) before the
script could look. A WebSocket callback refused with ``4401`` carries no
cookie; Dash's socket worker reports it to the page as a disconnect with reason
``"Unauthorized"``, which the script treats the same way.

The cookie holds only two timestamps, never the session or user, so it is safe
to leave readable by JS.
"""

import json
import time
from collections.abc import Mapping
from datetime import timedelta

DEADLINE_COOKIE = "dash_auth_deadline"


def deadline_cookie_header(  # noqa: PLR0913, PLR0917 — pure function of its inputs
    user: dict | None,
    request_cookies: Mapping[str, str],
    idle_timeout: timedelta | None,
    absolute_timeout: timedelta | None,
    secure: bool = False,
    now: float | None = None,
) -> str | None:
    """``Set-Cookie`` value telling the page when its session ends.

    Returns:
        The cookie for a logged-in ``user``; a deleting cookie when there is
        no user but the browser still holds one (logout, expiry); else None.
    """
    attrs = "; Path=/; SameSite=Lax" + ("; Secure" if secure else "")
    if user is None:
        if DEADLINE_COOKIE in request_cookies:
            return f"{DEADLINE_COOKIE}=; Max-Age=0{attrs}"
        return None
    now = time.time() if now is None else now
    deadlines = []
    if idle_timeout is not None:
        # The session cookie was just re-signed, so the idle clock restarts now.
        deadlines.append(now + idle_timeout.total_seconds())
    auth_time = user.get("_auth_time")
    if absolute_timeout is not None and isinstance(auth_time, (int, float)):
        deadlines.append(auth_time + absolute_timeout.total_seconds())
    if not deadlines:
        return None
    return f"{DEADLINE_COOKIE}={int(now)}_{int(min(deadlines))}{attrs}"


_SCRIPT = """(function () {
  var LOGOUT = %(logout)s;
  var re = /(?:^|;\\s*)%(cookie)s=(\\d+)_(\\d+)/;
  var seen = false, last = null, offset = 0, timer = null, gone = false;
  function expire() {
    if (!gone) { gone = true; window.location.assign(LOGOUT); }
  }
  // fresh: called right after one of this page's own responses, so a changed
  // cookie was set just now and its server time gives the clock offset.
  function check(fresh) {
    var m = document.cookie.match(re);
    if (!m) { if (seen) { expire(); } return; }
    if (m[0] !== last && (fresh || !seen)) { offset = m[1] * 1000 - Date.now(); }
    last = m[0];
    seen = true;
    var ms = m[2] * 1000 - offset - Date.now();
    clearTimeout(timer);
    if (ms <= 0) { expire(); return; }
    // Re-check at the deadline: another tab's activity may have extended it.
    timer = setTimeout(check, Math.min(ms + 1000, 2147483647));
  }
  var fetch0 = window.fetch;
  window.fetch = function () {
    return fetch0.apply(this, arguments).then(function (r) {
      check(true);
      return r;
    });
  };
  // Dash runs its callback socket inside a SharedWorker, which forwards only
  // the close reason to the page; "Unauthorized" is dash-auth's 4401 refusal.
  var SW0 = window.SharedWorker;
  if (SW0) {
    var SW = function (url, options) {
      var w = options === undefined ? new SW0(url) : new SW0(url, options);
      w.port.addEventListener("message", function (e) {
        var d = e.data;
        if (d && d.type === "disconnected" && d.payload &&
            d.payload.reason === "Unauthorized" && seen) { expire(); }
      });
      return w;
    };
    SW.prototype = SW0.prototype;
    window.SharedWorker = SW;
  }
  check(true);
})();"""


def _js(value: str) -> str:
    # json.dumps leaves "<" alone; escape it so "</script>" can't end the tag.
    return json.dumps(value).replace("<", "\\u003c")


def page_script(logout_url: str) -> str:
    """The inline script that watches the deadline cookie.

    Returns:
        JavaScript source for a ``<script>`` tag.
    """
    return _SCRIPT % {
        "logout": _js(logout_url),
        "cookie": DEADLINE_COOKIE,
    }
