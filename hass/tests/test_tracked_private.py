"""H21: fail, naming the path, if a private runtime file is tracked by Git (force-added or Hass-state-shaped).
Reads `git ls-files` only. Outside a checkout the repo test skips, except with GITHUB_ACTIONS=true, where it fails.
Also: the five root pages every reader opens first hold no operations runbook, and no tracked page says this repository is
private (it is public; a page that says otherwise invites the next operations note)."""

import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path, PurePosixPath
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
STATE_NAMES = frozenset({"conversation.sqlite3", "inbox.sqlite3", "writer.lock"})
BACKUP_RE = re.compile(r"hass-state-\d{8}T\d{6}Z")
ROOT_PAGES = ("AGENTS.md", "BUILD_LEDGER.md", "HERMES_HANDOFF.txt", "README.md", "README.txt")
# What an operations runbook is made of. Scope, rules and the loopback preview address are not in this list.
RUNBOOK_MARKS = (
    ("absolute home path", re.compile(r"(?:/home|/Users)/[\w.-]+")),
    ("ssh command", re.compile(r"\bssh\s+-")),
    ("service command", re.compile(r"\b(?:systemctl|journalctl)\b")),
    ("unit name", re.compile(r"[\w@-]+\.(?:service|timer|socket)\b")),
    ("key arrangement", re.compile(r"deploy key|sshCommand|host keys?", re.I)),
    ("says the repository is private", re.compile(r"repo(?:sitory)? is private|private (?:github|repository)", re.I)),
)
PRIVATE_CLAIM = RUNBOOK_MARKS[-1][1]


class NotACheckout(Exception):
    """git is missing, failed, or the folder is not the top of a checkout."""


def private_reasons(paths):
    """`<path>: <reason>` for every path that looks like Hass private state (first matching reason only)."""
    out = []
    for path in paths:
        parts = PurePosixPath(path).parts
        name = parts[-1] if parts else ""
        if name in STATE_NAMES:
            reason = f"Hass state file {name}"
        elif name.endswith((".sqlite3", ".db")) or ".sqlite3-" in name:
            reason = "database file"
        elif name == ".env" or (name.startswith(".env.") and name != ".env.example"):
            reason = "environment file"
        elif any(BACKUP_RE.fullmatch(p) for p in parts):
            reason = "hass-state backup"
        elif ".runtime" in parts:
            reason = ".runtime folder"
        else:
            continue
        out.append(f"{path}: {reason}")
    return out


def runbook_marks(text):
    """`line N: <mark>` for every line of a page that reads like an operations runbook."""
    return [f"line {n}: {name}" for n, line in enumerate(text.splitlines(), 1)
            for name, pattern in RUNBOOK_MARKS if pattern.search(line)]


def command_examples(text):
    """Each command a page shows: a line indented by exactly two spaces, joined with its backslash-continued lines."""
    out, current = [], []
    for line in text.splitlines():
        if current or re.match(r"  \S", line):
            current.append(line)
            if not line.endswith("\\"):
                out.append("\n".join(current))
                current = []
    return out


def git(repo, *args):
    try:
        run = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                             encoding="utf-8", errors="surrogateescape")
    except OSError as exc:
        raise NotACheckout(type(exc).__name__) from exc
    if run.returncode != 0:
        raise NotACheckout(f"git exit {run.returncode}")
    return run.stdout


def tracked_problems(repo):
    """Ignored-but-tracked paths first, then private-looking tracked paths (`-z`: names kept intact)."""
    if Path(git(repo, "rev-parse", "--show-toplevel").strip()).resolve() != Path(repo).resolve():
        raise NotACheckout("not the top of a checkout")
    ignored = [p for p in git(repo, "ls-files", "-ci", "--exclude-standard", "-z").split("\0") if p]
    tracked = [p for p in git(repo, "ls-files", "-z").split("\0") if p]
    return [f"{p}: tracked but ignored by .gitignore" for p in ignored] + private_reasons(tracked)


def pages_claiming_private(repo):
    """`<path>:<line>` for every line of a tracked .md or .txt page that says this repository is private."""
    out = []
    for path in git(repo, "ls-files", "-z", "--", "*.md", "*.txt").split("\0"):
        page = Path(repo) / path
        if path and page.is_file():
            lines = page.read_text(encoding="utf-8", errors="replace").splitlines()
            out += [f"{path}:{n}" for n, line in enumerate(lines, 1) if PRIVATE_CLAIM.search(line)]
    return out


def scan(repo, check=tracked_problems):
    try:
        return check(repo)
    except NotACheckout:
        if os.environ.get("GITHUB_ACTIONS") == "true":
            raise AssertionError("not a git checkout (CI must not skip this check)") from None
        raise unittest.SkipTest("not a git checkout") from None


class TrackedPrivateTests(unittest.TestCase):
    def test_repo_tracks_no_private_runtime_file(self):
        problems = scan(REPO)
        self.assertEqual(problems, [], "private runtime files are tracked:\n" + "\n".join(problems))

    def test_root_pages_hold_no_operations_runbook(self):
        for page in ROOT_PAGES:
            with self.subTest(page=page):
                self.assertEqual(runbook_marks((REPO / page).read_text(encoding="utf-8")), [], page)

    def test_no_tracked_page_says_the_repository_is_private(self):
        claims = scan(REPO, pages_claiming_private)
        self.assertEqual(claims, [], "this repository is public; these lines say it is private:\n" + "\n".join(claims))

    def test_private_claim_is_found_in_tracked_pages_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            git(tmp, "init", "-q")
            pages = {"LEDGER.md": "## Entry\nPushed to private GitHub.\n", "docs/RUNBOOK.txt": "The repo is private.\n",
                     "docs/PUBLISHING.md": "A gate-private repo is built from the verified commit.\n",
                     "tool.py": "# this repository is private\n", "draft.md": "This repository is private.\n"}
            for name, text in pages.items():
                (Path(tmp) / name).parent.mkdir(exist_ok=True)
                (Path(tmp) / name).write_text(text)
            git(tmp, "add", "LEDGER.md", "docs", "tool.py")  # draft.md stays untracked
            self.assertEqual(pages_claiming_private(tmp), ["LEDGER.md:2", "docs/RUNBOOK.txt:1"])

    def test_runbook_matcher_flags_each_mark_and_passes_what_the_pages_keep(self):
        # Synthetic lines: an invented host, user and unit.
        page = "\n".join([
            "Working copy: /home/example/repos/site", "Mac original: /Users/example/Documents/Site",
            "  ssh -N -L 127.0.0.1:3101:127.0.0.1:3101 examplehost", "  systemctl --user restart example.service",
            "  journalctl --user -n 50", "The server uses a repository-scoped write deploy key.",
            "Git core.sshCommand pins that key and GitHub host keys.", "This repository is private.",
            "Private GitHub: https://example.invalid/site"])
        self.assertEqual(runbook_marks(page), [
            "line 1: absolute home path", "line 2: absolute home path", "line 3: ssh command",
            "line 4: service command", "line 4: unit name", "line 5: service command", "line 6: key arrangement",
            "line 7: key arrangement", "line 8: says the repository is private",
            "line 9: says the repository is private"])
        kept = "\n".join([
            "Only bind to 127.0.0.1. No public proxy, tunnel URL, DNS change or publication.",
            "Keep the site private and bound to loopback. Use SSH forwarding for previews.",
            "    python3 storefront-mockup/community-server.py --port 3101", "view http://127.0.0.1:3101/ on that computer",
            "The sandbox runs as a user service on the operator's server.", "This repository is public.",
            "The Git-ignored repo path community-data points to the private data directory.",
            "Keep work private until the user explicitly requests public deployment."])
        self.assertEqual(runbook_marks(kept), [])

    def test_handoff_command_examples_work_as_written_in_a_shell(self):
        # A placeholder in angle brackets is a redirection to the shell, so each example is given to sh as written,
        # from a repository root whose community-data holds a database: the start example must hand python3 the
        # database path and its three words, and the backup example must make a readable copy with the real script.
        start, backup = command_examples((REPO / "HERMES_HANDOFF.txt").read_text(encoding="utf-8"))
        script = "reports/hermes-handoff/backup-community.py"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "community-data").mkdir()
            (root / script).parent.mkdir(parents=True)
            shutil.copy(REPO / script, root / script)
            with sqlite3.connect(root / "community-data/community.sqlite3") as db:
                db.execute("CREATE TABLE note (text TEXT)")
                db.execute("INSERT INTO note VALUES ('kept')")
            stub = 'python3() { printf "%s\\n" "$AVOSHACK_COMMUNITY_DB" "$@"; }\n'
            run = subprocess.run(["sh", "-euc", stub + start], cwd=root, capture_output=True, encoding="utf-8")
            self.assertEqual((run.returncode, run.stdout.splitlines(), run.stderr), (0, [
                "community-data/community.sqlite3", "storefront-mockup/community-server.py", "--port", "3101"], ""))
            run = subprocess.run(["sh", "-euc", backup], cwd=root, capture_output=True, encoding="utf-8")
            self.assertEqual((run.returncode, run.stderr), (0, ""))
            copy = "community-data/backups/community-YYYYMMDD-HHMM.sqlite3"
            self.assertEqual(sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()),
                             sorted(["community-data/community.sqlite3", copy, script]))
            with sqlite3.connect(root / copy) as db:
                self.assertEqual(db.execute("SELECT text FROM note").fetchall(), [("kept",)])

    def test_command_examples_reads_continued_lines_as_one_command(self):
        self.assertEqual(command_examples("Run:\n  A=1 \\\n    tool --x\ntext\n   3. a list item\n  tool two\n"),
                         ["  A=1 \\\n    tool --x", "  tool two"])

    def test_matcher_flags_private_paths_with_reason(self):
        self.assertEqual(private_reasons([
            "x/conversation.sqlite3", "a/inbox.sqlite3-wal", "state/writer.lock", "b.db", ".env", "commerce/.env.local",
            "backups/hass-state-20261031T120000Z/MANIFEST.json", "site/.runtime/x"]), [
            "x/conversation.sqlite3: Hass state file conversation.sqlite3", "a/inbox.sqlite3-wal: database file",
            "state/writer.lock: Hass state file writer.lock", "b.db: database file", ".env: environment file",
            "commerce/.env.local: environment file", "backups/hass-state-20261031T120000Z/MANIFEST.json: hass-state backup",
            "site/.runtime/x: .runtime folder"])

    def test_matcher_passes_lookalikes(self):
        self.assertEqual(private_reasons(["commerce/.env.example", "docs/hass-state-notes.md", "hass/statebackup.py",
                                          "dbtools/readme.md", "x.sqlite3.md", "hass-state-2026T1Z/a"]), [])

    def test_force_added_ignored_file_and_unicode_path_are_reported_intact(self):
        with tempfile.TemporaryDirectory() as tmp:
            git(tmp, "init", "-q")
            (Path(tmp) / ".gitignore").write_text("*.secret\n")
            (Path(tmp) / "a.secret").write_text("synthetic\n")
            (Path(tmp) / "dir é").mkdir()
            (Path(tmp) / "dir é" / "writer.lock").write_text("")
            git(tmp, "add", ".gitignore", "dir é/writer.lock")
            self.assertEqual(tracked_problems(tmp), ["dir é/writer.lock: Hass state file writer.lock"])
            git(tmp, "add", "-f", "a.secret")
            self.assertEqual(tracked_problems(tmp), [
                "a.secret: tracked but ignored by .gitignore", "dir é/writer.lock: Hass state file writer.lock"])

    def test_not_a_checkout_skips_locally_and_fails_in_ci(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "false"}):
                self.assertRaisesRegex(unittest.SkipTest, "^not a git checkout$", scan, tmp)
            with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}):
                self.assertRaisesRegex(AssertionError, "not a git checkout", scan, tmp)
                with mock.patch("subprocess.run", side_effect=FileNotFoundError("git")):
                    self.assertRaises(AssertionError, scan, REPO)

    def test_handoff_folder_holds_no_server_details(self):
        # The October migration records that named the server's paths, unit and key arrangement left this public
        # tree; what stays tracked in the folder (the brief, the backup helper, two checks) must not bring them back.
        # Tracked files only: an operator's checkout may hold Git-ignored private files beside them.
        try:
            kept = [p for p in git(REPO, "ls-files", "-z", "--", "reports/hermes-handoff").split("\0") if p]
        except NotACheckout:
            if os.environ.get("GITHUB_ACTIONS") == "true":
                raise AssertionError("not a git checkout (CI must not skip this check)") from None
            raise unittest.SkipTest("not a git checkout") from None
        self.assertIn("reports/hermes-handoff/backup-community.py", kept)  # the handoff's backup example runs it
        for path in kept:
            with self.subTest(page=path):
                self.assertEqual(runbook_marks((REPO / path).read_text(encoding="utf-8", errors="replace")), [], path)
