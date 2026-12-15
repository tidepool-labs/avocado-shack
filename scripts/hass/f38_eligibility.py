"""Project a counts-only F72 cadence receipt and same-message host binding offline.

The caller checks that the cadence surrounds one fresh inbound and that the host
binding refers to that message. This tool does not read settings or live state.
"""
import argparse
import re

CADENCE = re.compile(
    r"F72 CADENCE before=([0-9]{1,9}) after=([0-9]{1,9}) ratio=(?:[0-9]+(?:\.[0-9]+)?|inf) "
    r"verdict=(MAC-OWNER|MAC-NOT-OWNER|INCONCLUSIVE)(?: \[[^\r\n]*\])?"
)


def mac_status(receipt):
    match = CADENCE.fullmatch(receipt)
    if not match:
        return "INCONCLUSIVE"
    before, after = map(int, match.group(1, 2))
    if 20 <= before <= 60:
        if match[3] == "MAC-OWNER" and after >= max(90, 3 * before):
            return "YES"
        # A missing post-message stream isn't evidence of slow pulls.
        if match[3] == "MAC-NOT-OWNER" and after >= 20 and 2 * after <= 3 * before:
            return "NO"
    return "INCONCLUSIVE"


def main(argv=None):
    parser = argparse.ArgumentParser(description="Report chat eligibility from a counts-only F72 receipt.")
    parser.add_argument("--cadence", help="one F72 counts-only cadence line")
    parser.add_argument("--host-bind", choices=("Y", "N"), help="same inbound chat matched the host owner chat")
    args = parser.parse_args(argv)
    host = {"Y": "YES", "N": "NO"}.get(args.host_bind, "UNKNOWN")
    mac = "NOT_CHECKED" if args.cadence is None else mac_status(args.cadence)
    both = "NO" if "NO" in (host, mac) else "YES" if host == mac == "YES" else "UNVERIFIED"
    print(f"G-own-chat HOST={host} MAC={mac} BOTH={both}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
