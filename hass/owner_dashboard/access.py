"""The owner access gate (AGE-596, Spec Kit task T005; data model OwnerEntitlement.principal, OwnerEntitlement.state).

One fail-closed decision per request, made before any source is opened. Only the configured sign-in may say who is
asking: an object the approved owner sign-in supplies later, whose `verify(request)` returns a Session for a request it
verified itself, or None. Hass has no owner sign-in today, so the default is NO_SIGN_IN and every request is denied.
Nothing here reads a request header, cookie, query value, client address or URL secret as an identity: an ordinary
header such as X-Forwarded-User or Remote-User is a client claim and is never consulted.

A request is let through only when ALL hold: the dashboard is switched on; a sign-in is configured and verifies the
request without error; it returns a real Session with a nonempty principal and an aware expiry still in the future; and
that principal is an enrolled owner who is not revoked. Anything else, including an unexpected error, denies. The
answer is a Grant, which every view handler demands; nothing else can open a view.
"""
from dataclasses import dataclass, field
from datetime import datetime

from . import DashboardConfig
from .periods import utc

STATES = ("approved", "revoked", "not-approved")
_MINT = object()   # only authorize() holds this, so only authorize() makes a Grant


@dataclass(frozen=True)
class Session:
    """What a sign-in verified: `principal` (opaque; never shown or logged) whose session lasts until `expires`."""
    principal: str = field(repr=False)
    expires: datetime


@dataclass(frozen=True)
class OwnerEntitlement:
    principal: str = field(repr=False)
    state: str          # one of STATES; an unknown principal is not-approved


def entitlement(config, principal):
    """The OwnerEntitlement of `principal` under `config`, checked on every request. Revocation wins over enrollment; a
    switched-off dashboard, a malformed owner or revoked list, or an empty principal approves nobody."""
    if not isinstance(principal, str) or not principal:
        return OwnerEntitlement("", "not-approved")
    revoked = getattr(config, "revoked", None)
    if not isinstance(revoked, frozenset):
        return OwnerEntitlement(principal, "not-approved")
    if principal in revoked:
        return OwnerEntitlement(principal, "revoked")
    if isinstance(config, DashboardConfig) and config.switched_on() and principal in config.owners:
        return OwnerEntitlement(principal, "approved")
    return OwnerEntitlement(principal, "not-approved")


class _NoSignIn:
    """The default sign-in: Hass has no owner sign-in, so nothing is ever verified."""

    def verify(self, request):
        return None


NO_SIGN_IN = _NoSignIn()


@dataclass(frozen=True)
class Grant:
    """Proof that this request passed the gate: an approved owner with a live session. Made only by authorize()."""
    mint: object = field(repr=False, compare=False)
    entitlement: OwnerEntitlement
    expires: datetime

    def __post_init__(self):
        if self.mint is not _MINT:
            raise PermissionError("a Grant comes only from access.authorize")


def require(grant):
    """Refuse a view call that did not come through authorize()."""
    if type(grant) is not Grant or grant.entitlement.state != "approved":
        raise PermissionError("owner access is required")
    return grant


def authorize(request, config, sign_in, now):
    """A Grant for an approved owner with a live, verified session at `now`, else None (deny)."""
    now = utc(now)
    if not isinstance(config, DashboardConfig) or not config.switched_on() or sign_in is None:
        return None
    try:
        session = sign_in.verify(request)
        if type(session) is not Session:   # a string, dict or look-alike from a header is a claim, not a verification
            return None
        expires = utc(session.expires)
    except Exception:   # a failing sign-in denies; it never falls through to a view
        return None
    if expires <= now:
        return None
    granted = entitlement(config, session.principal)
    if granted.state != "approved":
        return None
    return Grant(_MINT, granted, expires)
