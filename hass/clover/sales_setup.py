"""Private owner terminal only. No key arguments, settings edits, sync, retries on writes or data output."""
from __future__ import annotations

import fcntl
import getpass
import os
from pathlib import Path
import stat
import sys
import time
import warnings

if __package__ in (None, ""):
    sys.path[0] = str(Path(__file__).resolve().parents[2])

from hass.clover import cli, client, credential, sales  # noqa: E402

NAME = "hass-read-sales"
USAGE = "Choose save, check or remove. Never type a key on the command line."


class Refused(Exception):
    """Only the fixed reasons below may reach the terminal."""


def _hidden():
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            value = getpass.getpass("Sales read key (hidden): ")
        except (getpass.GetPassWarning, EOFError, KeyboardInterrupt, OSError):
            raise Refused("Hidden input unavailable or cancelled. Nothing saved.") from None
    if not value or not value.isascii() or not value.isprintable() or " " in value or len(value) > 511:
        raise Refused("Invalid key format. Nothing saved.")
    return value.encode("ascii") + b"\n"


def _file(folder):
    try:
        info = os.stat(NAME, dir_fd=folder, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
        raise Refused("Unsafe sales file.")
    return info


def _save(folder):
    # Open only after hidden input succeeds. An existing file, including a link, is never replaced.
    data = _hidden()
    fd = os.open(NAME, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=folder)
    try:
        os.fchmod(fd, 0o600)
        if os.write(fd, data) != len(data):
            raise OSError
        os.fsync(fd)
    except (OSError, KeyboardInterrupt):
        # Only a partial new file made by this call, never an existing file.
        if os.path.samestat(os.fstat(fd), os.stat(NAME, dir_fd=folder, follow_symlinks=False)):
            os.unlink(NAME, dir_fd=folder)
        raise Refused("Save interrupted. Check the private folder.") from None
    finally:
        os.close(fd)


def _check(cfg, transport):
    # A small real order read using the same parser as sync. Do not open or change any sales database.
    try:
        token = credential.load_token(cfg.sales_token_file)
        reader = cli._client(cfg, token, transport, time.sleep, time.monotonic, sales.SalesClient)
        end = int(time.time() * 1000)
        sales.records(reader.orders(end - 60_000, end, "modifiedTime"))
    except credential.CredentialError:
        raise Refused("Sales key is missing or has unsafe permissions or format.") from None
    except client.CloverError as exc:
        if exc.status in (401, 403):
            raise Refused("Clover refused the sales key or read permissions.") from None
        if exc.status == 429:
            raise Refused("Clover rate limit. Try later.") from None
        raise Refused("Clover read unavailable.") from None
    except (sales.Unreadable, ValueError, OverflowError):
        raise Refused("Unexpected order response.") from None
    return "works"


def run(action, transport=None):
    if action not in ("save", "check", "remove"):
        raise Refused(USAGE)
    if not all(stream.isatty() for stream in (sys.stdin, sys.stderr, sys.stdout)):
        raise Refused("Use your own interactive terminal.")
    home = Path.home()
    directory = home / ".config/hass/clover"
    cfg, _ = cli._setup(str(home / ".local/state/hass/host/host.json"))
    if cfg.sales_token_file != str(directory / NAME):
        raise Refused("Dedicated sales path is not configured.")
    if directory.resolve(strict=True) != directory:
        raise Refused("Unsafe sales folder.")
    folder = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(folder)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise Refused("Sales folder must be private and owned by you.")
        # All actions lock the stable parent, including the failed-save cleanup and directory sync.
        # Locking the sales file itself would allow a new inode to appear under the same name.
        try:
            fcntl.flock(folder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("Sales setup is busy. Try again.") from None
        if (cli._same_file(cfg.sales_token_file, cfg.token_file)
                or cli._same_file(cfg.sales_token_file, cfg.effective_write_token_file)):
            raise Refused("A separate sales file is required.")
        current = _file(folder)
        if action == "save":
            if current:
                raise Refused("Sales file already exists. Nothing overwritten.")
            _save(folder)
            os.fsync(folder)
            return "saved"
        if current is None:
            raise Refused("No sales key saved.")
        if action == "remove":
            os.unlink(NAME, dir_fd=folder)
            os.fsync(folder)
            return "removed"
        return _check(cfg, transport)
    finally:
        os.close(folder)


def main(args=None, transport=None):
    args = sys.argv[1:] if args is None else args
    try:
        if len(args) != 1:
            raise Refused(USAGE)
        print(run(args[0], transport))
        return 0
    except Refused as exc:
        print(str(exc))
    except cli.Stop:
        print("Hass sales setup is unavailable.")
    except (Exception, KeyboardInterrupt):
        # Transport messages, OS error paths and configuration details never leave the process.
        print("Sales setup failed. Check the private folder and configuration.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
