"""AGE-8149: the `console` block of Hass's settings, for the console's server (hass/console_server.py) and for Hass's worker (hass/console_words.py).

Apart from the server because the worker's Python has no `cryptography`: nothing that needs it may be loaded from here.
"""
import json
import re

from hass import console_store, conversation

MOUNT = "/admin"
NAME = re.compile(r"[a-z][a-z'-]{0,19}")


class Off(Exception):
    """The console is off, or its settings can't be used. The text is a field name, never a value."""


def _port(port):
    if type(port) is not int or not 1024 <= port <= 65535:
        raise Off("port")
    return port


def settings(state):
    """(site, port, {name: chat}, passwords) from the settings as they are now, or Off."""
    try:
        known = conversation.load_settings(state)
        block = json.loads(conversation._config_bytes(state).decode("utf-8"))["settings"].get("console")
    except (conversation.ConfigError, OSError, ValueError, KeyError, AttributeError):
        raise Off("settings") from None
    if not isinstance(block, dict) or block.get("on") is not True:
        raise Off("off")
    site, port, people = block.get("site"), block.get("port"), block.get("people")
    if set(block) - {"passwords"} != {"on", "site", "port", "people"}:
        raise Off("console")
    passwords = block.get("passwords", False)
    if type(passwords) is not bool:
        raise Off("passwords")
    try:
        console_store.host_of(site)
    except (ValueError, TypeError, AttributeError):
        raise Off("site") from None
    _port(port)
    chats = {known["ownerChat"], *known.get("ownerChats", ()), *((known["gChat"],) if "gChat" in known else ())}
    if not isinstance(people, dict) or not people or not all(NAME.fullmatch(n) and isinstance(c, str) and c in chats and ";-;" in c for n, c in people.items()) \
            or len(set(people.values())) != len(people):
        raise Off("people")
    return site, port, people, passwords
