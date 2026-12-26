"""The owners' sign-in for the dashboard (AGE-8149): their pages at the console's own address. Built, off: nothing mounts it.

`front()` is `views.handle()` with the pages below. While the dashboard is switched off everything is the same fixed denial, and no store is
touched. The store (hass/console_passkeys.py) and `tell`, which texts one owner, are handed in: this package still writes nothing itself and
imports no writer. `people` maps the name somebody types, in small letters, to an owner.

- The first time, Hass texts a link. Opening it shows a button and changes nothing: Messages opens links on its own to draw a preview. The page is
  the same for any link: its secret stands behind the #, which a browser keeps to itself, so it is in no server's log on the way here. Pressing the
  button sends it in the form, spends the link, signs the phone in and goes to his own page, to make a passkey or a password.
- Later: Face ID or a fingerprint, or the name and password if the host allows passwords. On a device we don't remember, six digits by text as well.
- A wrong name, a wrong password, a locked one: the visitor always gets the page that asks for the six digits, and there the same sentence.
  `tell(who, words, until=None)`, where `until` is the moment the code in it stops working, must only put the text in a queue: a page that waits for a right password's text to go out would be slower, and say so.
- The cookies are random secrets, not identities: `verify` asks the store whose session it is, on every request. They are for this one host
  (`__Host-`), only over https, not readable by scripts, and not sent along when another site posts here. A post must also say that it comes from our own
  address (Origin). A browser says so only when the page lets it, so pages with a form have the referrer policy `same-origin`.
- Whether that person may look is still decided by access.authorize: enrolled, not revoked, session not over. It is asked again when the page is made.
- Scripts for the link, the passkey and clearing a private page are inline, each allowed by its hash.
  All links are relative, so the whole console can live under a path of the website.
"""
import secrets
from base64 import b64encode, urlsafe_b64decode, urlsafe_b64encode
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from hashlib import sha256
from html import escape
from pathlib import Path
from time import monotonic

from . import OFF, DashboardConfig, access, periods, views

COOKIE, DEVICE, WAITING = "__Host-console", "__Host-device", "__Host-code"
DEVICE_SECONDS, CODE_SECONDS = 365 * 86_400, 300
# All it ever texts an owner. Hass sends nothing else for it (console_words.collect), so a new text also needs a new version of Hass.
CODE_TEXT = "Your code for the Avocado Shack console is {}. It works for 5 minutes. If you are not signing in right now, somebody else tried: don't give it to anyone."
LOCKED_TEXT = "Somebody typed a wrong password or code for your Avocado Shack console too often, so your password is locked for a while. Face ID and the devices you are signed in on still work. Was it you? Text me: console. You get a new link."
PASSKEY_TEXT = "Face ID or a fingerprint was just set up for your Avocado Shack console. If that wasn't you, text me: sign out everywhere."
PASSWORD_TEXT = "The password of your Avocado Shack console was just changed. If that wasn't you, text me: sign out everywhere."
_MAX = 6000   # no field of ours is this long: a passkey's answer is the longest
PASSKEY, LINK = ((Path(__file__).resolve().parent / "static" / name).read_text(encoding="utf-8") for name in ("passkey.js", "link.js"))
PRIVATE = (Path(__file__).resolve().parent / "static" / "private-page.js").read_text(encoding="utf-8")
ACCOUNT = PRIVATE + "\n" + PASSKEY


def _headers(script=None):
    """The headers of a page of ours, which may run only this script. `same-origin`: with `no-referrer` a browser says `Origin: null` with our own forms."""
    more = {} if script == PRIVATE else {"Referrer-Policy": "same-origin"}
    headers = views.PRIVATE_HEADERS if script == PRIVATE else views.FORM_HEADERS
    if script:
        allowed = b64encode(sha256(script.encode("utf-8")).digest()).decode("ascii")
        connect = "connect-src 'self'; " if script in (PRIVATE, ACCOUNT) else ""
        more["Content-Security-Policy"] = dict(headers)["Content-Security-Policy"].replace(
            "style-src", f"script-src 'sha256-{allowed}'; {connect}style-src")
    return tuple((name, more.get(name, value)) for name, value in headers)


HEADERS = {script: _headers(script) for script in (None, PASSKEY, LINK, PRIVATE, ACCOUNT)}
WEAK = {"short": "That password is too short. Take at least 12 characters: three or four words are good.", "long": "That password is too long.",
        "common": "That password is too easy to guess. Three or four words of your own are good."}
AGAIN = '<p><a href="sign-in">Try again</a></p>'


class LinkSignIn:
    """One request. Only the same owner may still receive the page after it is built."""

    def __init__(self, store, clock):
        self.store, self.clock = store, clock
        self._principal = None

    def __repr__(self):
        return "LinkSignIn()"

    def verify(self, request):
        got = self.store.session(_cookie(request, COOKIE), self.clock())
        if not got or (self._principal is not None and got[0] != self._principal):
            return None
        self._principal = got[0]
        return access.Session(*got)


@dataclass(frozen=True)
class _Visit:
    request: views.Request
    form: tuple = field(repr=False)
    now: datetime
    store: object
    people: dict = field(repr=False)
    tell: object
    who: str | None = field(repr=False)   # the owner the gate let through, else None
    passwords: bool

    @property
    def session(self):
        return _cookie(self.request, COOKIE)

    def fields(self, *names):
        """The values of a form that has exactly these fields, once each; else a _Bad."""
        given = dict(self.form)
        if len(self.form) != len(names) or set(given) != set(names) or not all(isinstance(v, str) and len(v) <= _MAX for v in given.values()):
            raise _Bad()
        return [given[n] for n in names]

    def text(self, who, words, **more):
        """Text an owner; whether it is on its way. When not, the page goes on as always: otherwise it would tell a visitor that his password was right."""
        try:
            self.tell(who, words, **more)
            return True
        except Exception:   # noqa: BLE001 - the page that asks for the code says what to do when none comes
            return False


class _Bad(ValueError):
    pass


def _cookies(headers, wanted=COOKIE):
    return [value.strip() for name, line in headers if name.lower() == "cookie" for key, _, value in (part.partition("=") for part in line.split(";"))
            if key.strip() == wanted]


def _cookie(request, name):
    found = _cookies(request.headers, name)
    return found[0] if len(found) == 1 else None   # two of them: somebody planted one


def _set(name, value, seconds):
    return "Set-Cookie", f"{name}={value}; Path=/; Max-Age={seconds}; Secure; HttpOnly; SameSite=Lax"


def _go(where, *cookies, outcome="shown"):
    return views.Response(303, b"", outcome, views.PRIVATE_HEADERS + (("Location", where), *cookies))


def _show(title, body, status=200, outcome="shown", script=None):
    page = views._page(title, body + (f"<script>{script}</script>" if script else ""), css=views.BASE_CSS)
    return views.Response(status, page, outcome, HEADERS[script])


def _b64(raw):
    return urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64(text):
    try:
        return urlsafe_b64decode(text.encode("ascii") + b"=" * (-len(text) % 4))
    except ValueError:
        raise _Bad() from None


FIRST = _go("sign-in", outcome="denied")   # nobody is signed in here
SPENT = _show("Link not valid", "<h1>That link doesn't work any more.</h1><p>It works once, for ten minutes. Text the word console to Hass for a new one.</p>", 403, "denied")
_UNKNOWN = f"<h1>That didn't work.</h1><p>This passkey isn't one of ours, or the page was open for more than five minutes.</p>{AGAIN}"
UNKNOWN = _show("Not signed in", _UNKNOWN + "<p>No passkey here yet? Use your password, or text the word console to Hass. He sends you a link.</p>", 403, "denied")
UNKNOWN_WITHOUT_PASSWORD = _show("Not signed in", _UNKNOWN + "<p>No passkey here yet? Text the word console to Hass. He sends you a link.</p>", 403, "denied")


# signing in

def _signed_in(visit, got, where):
    """The cookies of a new session. This device is remembered from now on: next time his passkey is enough here."""
    device = visit.store.remember(got[0], visit.now)
    return _go(where, _set(COOKIE, *got), _set(DEVICE, device, DEVICE_SECONDS), _set(WAITING, "", 0), outcome="signed-in")


def _send_code(visit):
    """The `send` the store calls with a new code while nobody else can make one."""
    return lambda who, code: visit.text(who, CODE_TEXT.format(code), until=visit.store.ends(visit.now, CODE_SECONDS))


def _ask_code(got):
    """On to the page for the six digits, with a secret that fits the code that was texted, or one that fits nothing."""
    return _go("code", _set(WAITING, got.pending or secrets.token_urlsafe(32), CODE_SECONDS))


def not_checked():
    """What a wrong password gives, for a try that nobody looked at: too many at the moment (hass/console_server.py)."""
    return _go("code", _set(WAITING, secrets.token_urlsafe(32), CODE_SECONDS))


def _locked(visit, who):
    visit.text(who, LOCKED_TEXT)


def _passkey_form(action, challenge, label, *, passwords, **more):
    data = "".join(f' data-{k}="{escape(v)}"' for k, v in {"challenge": _b64(challenge), **more}.items())
    names = ("client", "data") if more else ("id", "client", "data", "signature")
    again = "Try again, or use a password." if passwords else "Please try again."
    return (f'<form class="filters" id="passkey" method="post" action="{action}"{data}>' + "".join(f'<input type="hidden" name="{n}">' for n in names)
            + f'<button type="submit">{label}</button></form><p id="passkey-note" hidden>That didn\'t work. {again}</p>')


def _sign_in_page(visit):
    password = ('<details><summary>Use a password</summary><form class="filters" method="post" action="password"><label for="name">Your first name</label>'
                '<input id="name" name="name" autocomplete="username" required maxlength="80"><label for="password">Password</label>'
                '<input id="password" name="password" type="password" autocomplete="current-password" required maxlength="200"><button type="submit">Sign in</button></form></details>')
    return _show("Sign in", "<h1>Avocado Shack</h1>" + _passkey_form("passkey", visit.store.challenge(visit.now), "Sign in with Face ID or fingerprint", passwords=visit.passwords)
                 + (password if visit.passwords else "") + "<p>First time here, or a new phone? Text the word console to Hass. He sends you a link.</p>", script=PASSKEY)


def _link_page(visit):
    """The same for everybody: only the browser knows the secret, and the script puts it in the form."""
    return _show("Sign in", '<h1>Avocado Shack</h1><form class="filters" id="link" method="post" action="sign-in" hidden><input type="hidden" name="t">'
                            '<button type="submit">Open the console</button><p>This phone stays signed in for 30 days. Only press it on your own phone.</p></form>'
                            '<p id="link-note">Open the link from Hass in your messages once more. No link, or an old one? Text the word console to Hass.</p>', script=LINK)


def _use_link(visit):
    secret, = visit.fields("t")
    got = visit.store.redeem(secret, visit.now)
    return SPENT if got is None else _signed_in(visit, got, "account")


def _use_passkey(visit):
    session, more = visit.store.sign_in(*map(_unb64, visit.fields("id", "client", "data", "signature")), _cookie(visit.request, DEVICE), visit.now, _send_code(visit))
    if session is not None:
        return _go("./", _set(COOKIE, *session), outcome="signed-in")
    return _ask_code(more) if more.pending else (UNKNOWN if visit.passwords else UNKNOWN_WITHOUT_PASSWORD)


def _use_password(visit):
    name, password = visit.fields("name", "password")
    who = visit.people.get(name.strip().casefold())
    got = visit.store.password(who, password, visit.now, _send_code(visit))
    if got.locked and not got.pending:
        _locked(visit, who)
    return _ask_code(got)


def _code_page(visit, wrong=False):
    if _cookie(visit.request, WAITING) is None:
        return FIRST
    no_text = "Then the name or password wasn't right, or it is locked for a while." if visit.passwords else "Please try signing in again."
    return _show("Your code", "<h1>Your code</h1>" + ("<p><strong>That didn't work.</strong> A code works once, for five minutes and three tries.</p>" if wrong else "")
                 + "<p>If what you gave was right, Hass is texting you six digits now.</p>"
                   '<form class="filters" method="post" action="code"><label for="code">Six digits</label><input id="code" name="code" inputmode="numeric" autocomplete="one-time-code" required maxlength="12">'
                   f'<button type="submit">Sign in</button></form><p>No text after a minute? {no_text}</p>{AGAIN}',
                 403 if wrong else 200, "denied" if wrong else "shown")


def _use_code(visit):
    code, = visit.fields("code")
    pending = _cookie(visit.request, WAITING)
    got, locked = visit.store.confirm(pending, "".join(code.split()), visit.now, passwords=visit.passwords)
    if locked:
        _locked(visit, visit.store.whose(pending))
    return _code_page(visit, wrong=True) if got is None else _signed_in(visit, got, "./")


# his own page

def _day(moment):
    return "never" if moment is None else f"{moment.astimezone(periods.PACIFIC):%B %-d, %Y}"


def _account(visit, note=""):
    challenge, person, has = visit.store.new_passkey(visit.session, visit.now)
    name = next((n for n, who in visit.people.items() if who == visit.who), "owner").title()
    rows = "".join(f'<li>Made {_day(made)}, last used {_day(used)}<form class="filters" method="post" action="remove-passkey"><input type="hidden" name="id" value="{_b64(i)}">'
                   '<button type="submit">Remove</button></form></li>' for i, made, used in visit.store.mine(visit.session, visit.now))
    password = ('<section class="card"><h2>Password</h2><p>For a device without Face ID or fingerprint. Each time you sign in with it, Hass also texts you six digits. A new password signs your other devices out.</p>'
                '<form class="filters" method="post" action="new-password"><label for="password">New password, at least 12 characters</label>'
                '<input id="password" name="password" type="password" autocomplete="new-password" required minlength="12" maxlength="200"><button type="submit">Save the password</button></form></section>')
    return _show("How you sign in", f'<h1>How you sign in, {escape(name)}</h1><p><a href="./">Go to the shop\'s numbers</a></p>' + (f"<p><strong>{escape(note)}</strong></p>" if note else "")
                 + '<section class="card"><h2>Face ID or fingerprint</h2><p>The easiest way. Your face or finger never leaves your phone.</p>'
                 + _passkey_form("new-passkey", challenge, "Set it up on this device", passwords=visit.passwords, person=_b64(person), name=name, has=" ".join(map(_b64, has))) + f"<ul>{rows}</ul></section>"
                 + (password if visit.passwords else "") + '<section class="card"><h2>Sign out everywhere</h2><p>Signs out every phone and computer, this one too.</p>'
                   '<form class="filters" method="post" action="sign-out"><button type="submit">Sign out everywhere</button></form></section>', 400 if note else 200, script=ACCOUNT)


def _new_passkey(visit):
    if not visit.store.add(visit.session, *map(_unb64, visit.fields("client", "data")), visit.now):
        return _account(visit, "That didn't work. Please try once more.")
    visit.text(visit.who, PASSKEY_TEXT)
    return _go("account")


def _remove_passkey(visit):
    visit.store.remove(visit.session, _unb64(*visit.fields("id")), visit.now)
    return _go("account")


def _new_password(visit):
    password, = visit.fields("password")
    try:
        saved = visit.store.set_password(visit.session, password, visit.now)
    except ValueError as weak:
        return _account(visit, WEAK.get(str(weak), WEAK["common"]))
    if not saved:
        return FIRST
    visit.text(visit.who, PASSWORD_TEXT)
    return _go("account", _set(DEVICE, visit.store.remember(visit.session, visit.now), DEVICE_SECONDS))


def _sign_out(visit):
    visit.fields()
    visit.store.sign_out(visit.who)
    return _go("sign-in", *(_set(name, "", 0) for name in (COOKIE, DEVICE, WAITING)))


# path -> (for looking, for a post, whether an owner must be signed in)
PAGES = {
    "/sign-in": (_sign_in_page, _use_link, False),
    "/link": (_link_page, None, False),
    "/passkey": (None, _use_passkey, False),
    "/password": (None, _use_password, False),
    "/code": (_code_page, _use_code, False),
    "/account": (_account, None, True),
    "/new-passkey": (None, _new_passkey, True),
    "/remove-passkey": (None, _remove_passkey, True),
    "/new-password": (None, _new_password, True),
    "/sign-out": (None, _sign_out, True),
}
PASSWORD_PAGES = frozenset({"/password", "/new-password"})


def front(request, form=(), *, now, config=OFF, store=None, sources=None, people=None, tell=None, passwords=False):
    """The Response to `request`; `form` is the (name, value) pairs of a posted form, read by the host only for a POST to one of PAGES."""
    response = _front(request, tuple(form), now, config, store, sources, people or {}, tell, passwords is True)
    return replace(response, body=b"") if request.method == "HEAD" else response


def _owners(config, people):
    """Only the two owner names, mapped by the host to distinct, individually enrolled principals."""
    if not isinstance(config, DashboardConfig) or not config.switched_on():
        return False
    if not isinstance(people, dict) or not people or not people.keys() <= {"mike", "graham"}:
        return False
    if not all(isinstance(who, str) and who.strip() for who in people.values()):
        return False
    named = frozenset(people.values())
    return len(named) == len(people) and config.owners <= named


def _private_page(response, grant, now, *, account=False):
    """Discard a late page and limit a delivered page to the remaining session. No principal or session ID in HTML."""
    if grant is None:
        return FIRST
    left = (grant.expires - periods.utc(now)) // timedelta(milliseconds=1)
    if left <= 0:
        return FIRST
    until = grant.expires.isoformat()
    body = response.body
    if body:
        if body.count(b"<main>") != 1 or body.count(b"</main>") != 1:
            return views.FAILED
        opening = (f'<noscript>Enable JavaScript to open the shop.</noscript>'
                   f'<main hidden data-owner-ms="{left}" data-owner-until="{until}">')
        body = body.replace(b"<main>", opening.encode(), 1)
        if not account:
            body = body.replace(b"</main>", b"<script>" + PRIVATE.encode() + b"</script></main>", 1)
    headers = HEADERS[ACCOUNT if account else PRIVATE] + (("X-Owner-Until", until),)
    return replace(response, body=body, headers=headers)


def _front(request, form, now, config, store, sources, people, tell, passwords):
    if store is None or tell is None or not _owners(config, people):
        return views.DENIED
    if not passwords and request.path in PASSWORD_PAGES:
        return views.NOT_FOUND
    start = monotonic()

    def clock():
        return now + timedelta(seconds=monotonic() - start)

    sign_in = LinkSignIn(store, clock)
    if request.path not in PAGES:
        response = views.handle(request, now=now, config=config, sign_in=sign_in, sources=sources)
        if response.outcome == "shown":
            return _private_page(response, access.authorize(request, config, sign_in, clock()), clock())
        return FIRST if response.outcome == "denied" and request.method in views.METHODS else response
    look, post, signed_in = PAGES[request.path]
    if request.method in views.METHODS:
        page = look
        if request.query:   # none of these pages takes one, and a secret must not come this way
            return views.BAD_REQUEST
    elif request.method != "POST":
        return views.NOT_ALLOWED
    else:
        page = post
        said = {wanted: [value for name, value in request.headers if name.lower() == wanted] for wanted in ("origin", "sec-fetch-site")}
        if said["origin"] != [store.origin] or said["sec-fetch-site"] not in ([], ["same-origin"]):   # another page sent this form, also one of a neighbour
            return views.BAD_REQUEST                                                                 # address; or a browser that does not say from where
    if page is None:
        return views.NOT_FOUND
    grant = access.authorize(request, config, sign_in, now)
    if signed_in and grant is None:
        return FIRST
    if request.method == "HEAD" and request.path == "/account":
        # Check after delivery, once the page is listening for sign-out. No challenge or data read.
        return _private_page(views.Response(200, b"", "shown"), grant, clock(), account=True)
    try:
        response = page(_Visit(request, form, now, store, people, tell, grant and grant.entitlement.principal, passwords))
        if signed_in and response.body:
            return _private_page(response, access.authorize(request, config, sign_in, clock()), clock(), account=True)
        return response
    except _Bad:
        return views.BAD_REQUEST
    except Exception:   # the store can't be used: nobody is signed in, nothing is shown
        return views.FAILED
