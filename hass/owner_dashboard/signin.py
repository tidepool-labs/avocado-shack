"""The owners' sign-in for the dashboard (AGE-8149): a link that works once, then a cookie on that phone. Built, off: nothing mounts it.

`front()` is `views.handle()` with one more page, SIGN_IN. While the dashboard is switched off that page is the same fixed denial as
everything else, and no store is touched. The store of links and sessions (hass/console_store.py) is handed in: this package still
writes nothing itself and imports no writer.

- Opening the link shows a button and changes nothing. Messages and other apps open links on their own to draw a preview; that must
  not use the link up. The page is the same for any link, right or wrong, so it tells a stranger nothing.
- Pressing the button (POST) spends the link and sets the cookie. A link that is wrong, used or too old gets one fixed page.
- The cookie is a random secret, not an identity: `verify` asks the store whose session it is, on every request. It is for this one
  host (`__Host-`), only over https, not readable by scripts, and not sent along when another site posts here.
- Whether that person may look is still decided by access.authorize: enrolled, not revoked, session not over.
"""
from html import escape

from . import OFF, access, views

SIGN_IN = "/sign-in"
COOKIE = "__Host-console"
_MAX = 200   # no link or cookie of ours is this long


class LinkSignIn:
    """The configured sign-in for access.authorize. `clock` returns the aware time now."""

    def __init__(self, store, clock):
        self.store, self.clock = store, clock

    def __repr__(self):
        return "LinkSignIn()"

    def verify(self, request):
        found = _cookies(request.headers)
        got = self.store.session(found[0], self.clock()) if len(found) == 1 else None   # two of them: somebody planted one
        return access.Session(*got) if got else None


def _cookies(headers):
    return [value.strip() for name, line in headers if name.lower() == "cookie" for key, _, value in (part.partition("=") for part in line.split(";"))
            if key.strip() == COOKIE]


def _one(pairs):
    """The link's secret from exactly one pair ("t", secret), else None."""
    return pairs[0][1] if len(pairs) == 1 and pairs[0][0] == "t" and isinstance(pairs[0][1], str) and 0 < len(pairs[0][1]) <= _MAX else None


SPENT = views.Response(403, views._page("Link not valid", "<h1>That link doesn't work any more.</h1><p>It works once, for ten minutes. "
                                                         "Text Hass: console. You get a new one.</p>"), "denied")


def _button(secret):
    return views.Response(200, views._page("Sign in", f'<h1>Avocado Shack</h1><form class="filters" method="post" action="{SIGN_IN}">'
                                                      f'<input type="hidden" name="t" value="{escape(secret)}"><button type="submit">Open the console</button></form>'
                                                      "<p>This phone stays signed in for 30 days. Only press it on your own phone.</p>"), "shown")


def front(request, form=(), *, now, config=OFF, store=None, sources=None):
    """The Response to `request`; `form` is the (name, value) pairs of a posted form, read by the host only for a POST to SIGN_IN."""
    if request.path != SIGN_IN:
        return views.handle(request, now=now, config=config, sign_in=access.NO_SIGN_IN if store is None else LinkSignIn(store, lambda: now), sources=sources)
    response = _sign_in(request, form, now, config, store)
    return views.replace(response, body=b"") if request.method == "HEAD" else response


def _sign_in(request, form, now, config, store):
    if store is None or not config.switched_on():
        return views.DENIED
    if request.method in views.METHODS:
        secret = _one(request.query)
        return SPENT if secret is None else _button(secret)
    if request.method != "POST":
        return views.NOT_ALLOWED
    try:
        got = store.redeem(_one(form), now)
    except Exception:   # the store can't be used: nobody is signed in
        return views.FAILED
    if got is None:
        return SPENT
    cookie = f"{COOKIE}={got[0]}; Path=/; Max-Age={got[1]}; Secure; HttpOnly; SameSite=Lax"
    return views.Response(303, b"", "signed-in", views.PRIVATE_HEADERS + (("Location", "/"), ("Set-Cookie", cookie)))
