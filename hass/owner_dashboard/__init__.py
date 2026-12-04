"""Hass owner dashboard (Spec Kit feature hass-owner-dashboard; build issue AGE-596). Design: docs/hass/OWNER-DASHBOARD.md.

A private, read-only view of the shop's till inventory (and later sales, margin, website and Hass activity where a source
qualifies) for individually approved owners only. This package is the T002 skeleton: it holds the switch and the boundary
rules every later module keeps; it serves nothing yet.

SWITCHED OFF. Hass has no owner sign-in today, so the dashboard ships off: the default configuration (OFF) has no enrolled
owner, and it opens only when it is explicitly enabled AND at least one owner is enrolled. Enrolling an owner and choosing
the sign-in are separate, later owner decisions; nothing here reads host.json, a credential or a request header.

Boundary (proved by hass/tests/test_owner_dashboard_access.py):
- No public route. Nothing in the storefront, the site generator, the publish path or a deploy unit loads this package,
  and no published site file carries a dashboard path.
- Read only. Dashboard modules import only the hass read modules in ALLOWED_HASS_IMPORTS (the private till cache in sqlite
  read-only mode and its pure helpers), never their writers (HASS_WRITERS) or private names, and no outbound transport
  (OUTBOUND_MODULES): no Clover client, sync, sender or
  writer, no report writer, no publish or release code, no mail. A new read source is added here deliberately, in review.
"""
from dataclasses import dataclass, field

# The only hass modules a dashboard module may import. All read or pure: cache.read/history open the private cache with
# sqlite mode=ro; reads and mapper are formatting/matching helpers; content_model is the validated content shape.
ALLOWED_HASS_IMPORTS = frozenset({
    "hass.clover.cache",
    "hass.clover.reads",
    "hass.clover.mapper",
    "hass.content_model",
})

# Writers inside those modules a dashboard module never reaches, by import or through the module (`cache.write_items`): they
# open the real cache for writing. Private (underscore) names and star imports of an allowlisted module are refused as well.
# The test derives each module's writers from its source, so a new writer there fails it until it is listed here.
HASS_WRITERS = {
    "hass.clover.cache": frozenset({"write_items", "record_failure"}),
}

# Outbound transports and process launchers a dashboard module never imports (top-level names and their submodules).
OUTBOUND_MODULES = frozenset({
    "asyncio", "ftplib", "http.client", "imaplib", "poplib", "requests", "smtplib", "socket", "ssl", "subprocess",
    "telnetlib", "urllib.request", "urllib3", "xmlrpc",
})


@dataclass(frozen=True)
class DashboardConfig:
    """The dashboard switch. `owners` is the set of individually enrolled owner principals (opaque, never shown or logged);
    `revoked` lists principals whose access was withdrawn: they are denied on their next request, even mid-session and
    even while still listed in `owners` (hass.owner_dashboard.access)."""
    enabled: bool = False
    owners: frozenset = field(default=frozenset(), repr=False)    # principals never appear in a repr or a log line
    revoked: frozenset = field(default=frozenset(), repr=False)

    def switched_on(self):
        """True only for an explicit boolean True switch with at least one enrolled owner. A truthy string such as "false"
        read from a file, or an enabled switch with nobody enrolled, stays off."""
        return self.enabled is True and isinstance(self.owners, frozenset) and len(self.owners) > 0


OFF = DashboardConfig()
