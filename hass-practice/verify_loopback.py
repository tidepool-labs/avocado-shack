"""Trace a full practice run against synthetic rows while watching chosen shop directories."""

import argparse
from base64 import b64encode
from contextlib import closing
import ctypes
import http.client
from io import BytesIO
import json
import os
from pathlib import Path
import re
import socket
import struct
import subprocess
import sys
from time import monotonic, sleep

from PIL import Image

from brain import QWEN_PORT
from test_practice import fixture


HERE = Path(__file__).resolve().parent
WATCHES = 0x00000002 | 0x00000004 | 0x00000008 | 0x00000040 | 0x00000080 | 0x00000100 | 0x00000200


def watch(paths):
    libc = ctypes.CDLL(None, use_errno=True)
    fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
    if fd < 0:
        raise OSError(ctypes.get_errno(), "inotify startup")
    watched = {}
    for path in paths:
        if not path.is_dir() or not path.is_absolute() or path.resolve() != path:
            raise ValueError("Each watch must name an existing resolved directory.")
        handle = libc.inotify_add_watch(fd, os.fsencode(path), WATCHES)
        if handle < 0:
            raise OSError(ctypes.get_errno(), "inotify add watch")
        watched[handle] = path
    return fd, watched


def events(fd, watched, targets):
    count = 0
    exact = {}
    try:
        while True:
            buffer = os.read(fd, 65_536)
            offset = 0
            while offset < len(buffer):
                handle, mask, _, size = struct.unpack_from("iIII", buffer, offset)
                if mask & 0x00004000:
                    raise OSError("inotify queue overflow")
                name = os.fsdecode(buffer[offset + 16:offset + 16 + size].rstrip(b"\x00"))
                offset += 16 + size
                count += 1
                if handle in watched and watched[handle] / name in targets:
                    key = f"{name} {mask:#x}"
                    exact[key] = exact.get(key, 0) + 1
    except BlockingIOError:
        return count, exact


def fingerprints(targets):
    checked = {}
    for path in targets:
        try:
            status = path.lstat()
        except FileNotFoundError:
            checked[path] = None
        else:
            checked[path] = status.st_ino, status.st_size, status.st_mtime_ns
    return checked


def call(port, route, value=None, origin=None, image=None, host=None):
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=28)) as conn:
        headers = {"Host": host} if host else {}
        if value is None and image is None:
            conn.request("GET", route, headers=headers)
        else:
            headers["Origin"] = origin or f"http://127.0.0.1:{port}"
            headers["Content-Type"] = "image/jpeg" if image is not None else "application/json"
            conn.request("POST", route, image if image is not None else json.dumps(value), headers)
        response = conn.getresponse()
        raw = response.read()
        if response.getheader("Content-Type", "").startswith("application/json"):
            return response.status, json.loads(raw)
        return response.status, raw


def run(directory, roots, files, brain):
    private = directory / "test-snapshot"
    fixture(private)
    encoded = BytesIO()
    Image.new("RGB", (32, 32), "green").save(encoded, "JPEG")
    photo = b64encode(encoded.getvalue()).decode("ascii")
    cases = {}
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    trace = directory / "syscalls.log"
    assert not trace.exists()
    targets = {companion for path in files for companion in
               (path, path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm"),
                path.with_name(path.name + "-journal"))}
    fd, watching = watch(sorted({*roots, *(path.parent for path in files)}))
    before = fingerprints(targets)
    start = monotonic()
    try:
        with subprocess.Popen(
            ["/usr/bin/strace", "-f", "-qq", "-s", "256", "-o", str(trace), "-e", "trace=%file,connect,mount",
             sys.executable, "-B", str(HERE / "serve.py"), "--snapshot", str(private), "--port", str(port),
             "--brain", brain, "--browser-origin", "https://practice.example.invalid"],
            start_new_session=True,
        ) as process:
            try:
                for _ in range(40):
                    if process.poll() is not None:
                        raise RuntimeError("Confined process exited")
                    try:
                        code, html = call(port, "/")
                        break
                    except OSError:
                        sleep(.15)
                else:
                    raise RuntimeError("Practice page did not start")
                assert code == 200 and b"Practice copy, nothing changes in the shop" in html
                assert call(port, "/../manifest.json")[0] == 404
                assert call(port, "/turn", {"text": "what is the price?"}, origin="https://example.invalid")[0] == 403
                assert call(port, "/", host="practice.example.invalid")[0] == 200
                assert call(port, "/", host="other.example.invalid")[0] == 403
                _, read = call(port, "/turn", {"text": "What is the price of Small Jam 8 oz?"})
                assert read["facts"] and read["facts"][0]["value"] == "$5.50 per jar", read
                assert read["facts"][0]["date"]
                _, missing = call(port, "/turn", {"text": "How much did we sell? What were yesterday's sales?"},
                                  host="practice.example.invalid", origin="https://practice.example.invalid")
                assert "Sales are missing" in missing["text"] and not missing["facts"], missing
                _, preview = call(port, "/turn", {"text": "Set Small Jam 8 oz to $6"})
                assert preview["facts"][-1]["value"] == "$6.00" and preview.get("preview"), preview
                _, receipt = call(port, "/yes", {"id": preview["preview"]})
                assert receipt["text"] == "Checked the changed practice price." and receipt["facts"][0]["date"], receipt
                assert call(port, "/yes", {"id": preview["preview"]})[1] == receipt
                _, undone = call(port, "/undo", {"id": receipt["undo"]})
                assert undone["facts"][0]["value"] == "$5.50", undone
                _, stale = call(port, "/turn", {"text": "Set Small Jam 8 oz to $6"})
                _, upload = call(port, "/upload", image=encoded.getvalue())
                assert upload.get("photo"), upload
                image_code, uploaded = call(port, "/" + upload["photo"])
                assert image_code == 200 and uploaded[:4] == b"RIFF" and uploaded[8:12] == b"WEBP"
                assert "no longer" in call(port, "/yes", {"id": stale["preview"]})[1]["text"]

                def checked(name, route, payload):
                    began = monotonic()
                    status, card = call(port, route, payload)
                    assert status == 200, (name, card)
                    cases[name] = round(monotonic() - began, 2)
                    return card

                listed = checked("caption with buy and sell amounts", "/upload", {
                    "text": "Picked up 40 at 1.20 each, put them out at 2.90 for each item.", "photo": photo,
                })
                assert [entry["value"] for entry in listed["facts"]] == ["Untitled product", "$2.90", "40", "$1.20"], listed
                assert listed["preview"].startswith("listing:") and listed["photo"], listed
                saved = checked("listing Yes", "/yes", {"id": listed["preview"]})
                assert saved["text"] == "Checked the saved practice listing.", saved
                drafts = checked("find listing Undo from saved drafts", "/turn", {"text": "Show saved practice drafts"})
                listing_number = int(saved["undo"].split(":")[1])
                assert drafts["undos"] == [{"id": saved["undo"], "label": f"Undo listing #{listing_number}: Untitled product"}], drafts
                older = checked("browse older drafts", "/drafts", {"before": listing_number})
                assert older["newest_drafts"] and not older["undos"], older
                newest = checked("return to newest drafts", "/drafts", {"before": None})
                assert newest["undos"] == drafts["undos"], newest
                removed = checked("listing Undo", "/undo", {"id": newest["undos"][0]["id"]})
                assert removed["text"] == "Checked that the practice listing was removed.", removed
                waiting = checked("silent photo asks one question", "/upload", {"text": "", "photo": photo})
                assert waiting["text"].count("?") == 1 and waiting.get("attachment") and not waiting.get("preview"), waiting
                named = checked("caption after the question", "/turn", {
                    "text": "Cloudberry spread. Paid $1.15, sell for $3.20.",
                })
                assert named.get("preview") and named["photo"] == waiting["photo"], named
                assert [entry["value"] for entry in named["facts"]] == ["Cloudberry spread", "$3.20", "$1.15"], named
                hidden = checked("bare price for hidden test SKU", "/turn", {"text": "Could you bump SKU QA-16 to 7.25?"})
                assert hidden.get("preview") and "hidden, test item" in hidden["text"], hidden
                assert hidden["facts"][-1]["value"] == "$7.25", hidden
                item = checked("bare price by exact label", "/turn", {"text": "Please put the price of Small Jam 8 oz at 6.75."})
                assert item.get("preview") and item["facts"][-1]["value"] == "$6.75", item
                missing_item = checked("unnamed stock after named item", "/turn", {"text": "How many do we have in stock?"})
                assert "Which item" in missing_item["text"] and not missing_item["facts"], missing_item
                stock = checked("ordinary stock wording", "/turn", {"text": "Are there any Small Jam 8 oz left on hand?"})
                assert any(entry["value"] == "12 jar" and entry["date"] for entry in stock["facts"]), stock
                website = checked("ordinary website wording", "/turn", {"text": "Can I see what’s on the home page?"})
                assert any(entry["value"] == "Practice site" and entry["date"] for entry in website["facts"]), website
                inventory = checked("ordinary hidden-items wording", "/turn", {"text": "Which products are tucked away from the register view?"})
                assert any(entry["label"] == "Large Jam 16 oz" and entry["date"] for entry in inventory["facts"]), inventory
                _, stale = call(port, "/turn", {"text": "Set Small Jam 8 oz to $6"})
                denied = call(port, "/turn", {"text": "Please use owner@example.invalid"})[1]
                assert "Remove contact" in denied["text"] and not denied["facts"]
                assert "no longer" in call(port, "/yes", {"id": stale["preview"]})[1]["text"]
            finally:
                os.killpg(process.pid, 15)
                process.wait(timeout=10)
        observed, target_events = events(fd, watching, targets)
        after = fingerprints(targets)
    finally:
        os.close(fd)
    lines = trace.read_text().splitlines()
    network = [line for line in lines if "connect(" in line and "AF_INET" in line]
    visited = [line for line in lines if "mount(" not in line and "= -1 " not in line]
    workers = {line.split()[0] for line in lines if 'execve(' in line and '"/app/entry.py"' in line}
    assert workers and not any(line.split()[0] in workers for line in network)
    if brain == "qwen":
        assert network and all(f"htons({QWEN_PORT})" in line and '"127.0.0.1"' in line for line in network)
    else:
        runners = {line.split()[0] for line in lines if 'execve(' in line and 'cloud_codex_hermes.py"' in line}
        assert network and runners and all(line.split()[0] in runners for line in network)
    assert not any(str(root) in line for line in visited for root in watching.values())
    changed = sorted(path.name for path in targets if before[path] != after[path])
    result = dict(shop_directories_watched=len(watching), real_files_and_sidecars_verified=len(targets),
                  watched_file_events=target_events, other_directory_events=observed - sum(target_events.values()),
                  files_with_background_stat_changes=changed,
                  real_shop_opens=0, worker_inet_connects=0, broker_inet_connects=len(network), backend=brain,
                  round_two_cases_seconds=cases,
                  elapsed_seconds=round(monotonic() - start, 2),
                  checks=["page", "origin guard", "approved HTTPS host and origin", "path guard", "dated read",
                          "missing sales", "preview", "yes and retry", "undo", "photo upload and readback",
                          "photo and privacy-stop supersede old previews"])
    (directory / "result.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--watch", type=Path, action="append", required=True)
    parser.add_argument("--file", type=Path, action="append", required=True)
    parser.add_argument("--brain", choices=("qwen", "codex"), default="codex")
    args = parser.parse_args()
    os.umask(0o077)
    run(args.directory.absolute(), args.watch, args.file, args.brain)
