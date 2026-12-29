"""Start the practice page with a loopback listener and a confined child."""

import argparse
import base64
from contextlib import closing
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
from urllib.parse import urlsplit

from guards import PRIVACY, mention
from shop import Shop, plan, reply


HERE = Path(__file__).resolve().parent
BRAIN_NAMES = ("codex", "qwen", "offline")
MAX_TURN = 1200
MAX_IMAGE = 2_000_000
MAX_PACKET = 4 * ((MAX_IMAGE + 2) // 3) + 8192


def receive(stream):
    line = stream.readline(MAX_PACKET + 1)
    if not line:
        return None
    if len(line) > MAX_PACKET or not line.endswith(b"\n"):
        raise ValueError("Invalid broker message")
    return json.loads(line)


def send(stream, value):
    stream.write(json.dumps(value, ensure_ascii=True).encode() + b"\n")
    stream.flush()


def broker(channel, brain):
    from brain import BACKENDS

    with channel.makefile("rwb") as stream:
        while (packet := receive(stream)) is not None:
            result = {}
            if (type(packet) is dict and set(packet) == {"request", "context", "image"}
                    and isinstance(packet["request"], str) and len(packet["request"]) <= MAX_TURN
                    and type(packet["context"]) is dict and not PRIVACY.search(packet["request"])):
                try:
                    image = packet.pop("image")
                    if image is not None:
                        pixels = base64.b64decode(image, validate=True)
                        if not (len(pixels) <= MAX_IMAGE and pixels.startswith(b"\xff\xd8\xff")):
                            raise ValueError("Invalid model attachment")
                        image = "data:image/jpeg;base64," + image
                    result = plan(BACKENDS[brain](packet, image))
                except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError,
                        subprocess.TimeoutExpired, http.client.HTTPException):
                    pass
            send(stream, result)


def https_origin(value):
    if (value and not re.fullmatch(r"https://[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?(?::[0-9]{1,5})?", value)
            or value and urlsplit(value).port == 0):
        raise ValueError("The approved browser origin must be an exact HTTPS origin.")
    return value


class Page(HTTPServer):
    def __init__(self, listener, brain, root, browser_origin):
        super().__init__(listener.getsockname(), Handler, bind_and_activate=False)
        self.socket.close()
        self.socket = listener
        self.brain = brain
        self.root = root
        self.browser_origin = browser_origin
        self.timeout = 5

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(5)
        return connection, address


class Handler(BaseHTTPRequestHandler):
    def log_message(self, _format, *_args):
        # No owner text, file names, URL data or addresses in process logs.
        return

    def headers_ok(self, post=False):
        port = self.server.server_address[1]
        host = self.headers.get("Host", "")
        local_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        proxy = self.server.browser_origin
        proxy_host = urlsplit(proxy).netloc if proxy else None
        if host not in local_hosts and host != proxy_host:
            return False
        origin = self.headers.get("Origin")
        proxy_origin_ok = proxy and origin == proxy and (host == proxy_host or host in local_hosts)
        if post and not (proxy_origin_ok or host in local_hosts and origin == f"http://{host}"):
            return False
        return self.headers.get("Sec-Fetch-Site") not in {"cross-site", "same-site"}

    def response(self, content, content_type, code=200):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; object-src 'none'; frame-ancestors 'none'; "
                         "base-uri 'none'; form-action 'self'")
        self.end_headers()
        self.wfile.write(content)

    def json(self, value, code=200):
        self.response(json.dumps(value).encode(), "application/json; charset=utf-8", code)

    def do_GET(self):
        if not self.headers_ok():
            self.json(reply("This is a local practice page."), 403)
            return
        route = urlsplit(self.path).path
        assets = {"/": ("index.html", "text/html; charset=utf-8"), "/style.css": ("style.css", "text/css"),
                  "/page.js": ("page.js", "text/javascript")}
        if route in assets:
            name, mime = assets[route]
            self.response((HERE / name).read_bytes(), mime)
            return
        with closing(Shop(self.server.root)) as shop:
            if route == "/activity":
                rows = shop.db.execute("SELECT response FROM turn ORDER BY id DESC LIMIT 30").fetchall()
                self.json([json.loads(row[0]) for row in reversed(rows)])
                return
            image = re.fullmatch(r"/(photo|upload)/([A-Za-z0-9-]{1,60})", route)
            if image:
                table, ref = image.groups()
                found = shop.db.execute(f"SELECT bytes FROM {table} WHERE id=?", (ref,)).fetchone()
                if found:
                    self.response(found["bytes"], "image/webp")
                    return
        self.json(reply("That page is unavailable."), 404)

    def data(self, max_bytes, content_type):
        if self.headers.get("Transfer-Encoding") is not None or self.headers.get_content_type() != content_type:
            raise ValueError("Invalid content type")
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit() or len(lengths[0]) > 8:
            raise ValueError("Invalid content length")
        length = int(lengths[0])
        if not 1 <= length <= max_bytes:
            raise ValueError("Request too large")
        data = self.rfile.read(length)
        if len(data) != length:
            raise ValueError("Incomplete request")
        return data

    def do_POST(self):
        if not self.headers_ok(post=True):
            self.json(reply("Open the practice page first."), 403)
            return
        try:
            self.post()
        except (ValueError, TypeError, OSError):
            self.json(reply("I could not use that request."), 400)

    def post(self):
        with closing(Shop(self.server.root)) as shop:
            if self.path == "/upload":
                self.json(self.upload(shop))
                return
            payload = json.loads(self.data(8192, "application/json"))
            if type(payload) is not dict:
                raise ValueError("Invalid input")
            if self.path == "/turn" and set(payload) == {"text"}:
                self.json(self.turn(shop, payload["text"]))
                return
            if self.path in {"/yes", "/undo"} and set(payload) == {"id"}:
                ref = payload["id"]
                if (type(ref) is int and 0 < ref <= 2**63 - 1 or
                        isinstance(ref, str) and re.fullmatch(r"listing:[1-9][0-9]{0,17}", ref)):
                    self.json(shop.act(self.path[1:], ref))
                    return
            if self.path == "/select" and set(payload) == {"item", "field"}:
                self.json(self.select(shop, payload))
                return
            if self.path == "/drafts" and set(payload) == {"before"}:
                before = payload["before"]
                if before is None or type(before) is int and 0 < before <= 2**63 - 1:
                    with shop.transaction():
                        shop.supersede()
                        result = shop.drafts(before)
                        shop.record(result)
                    self.json(result)
                    return
            raise ValueError("Unknown request")

    def select(self, shop, payload):
        with shop.transaction():
            row = shop.db.execute("SELECT response FROM turn ORDER BY id DESC LIMIT 1").fetchone()
            choices = json.loads(row["response"])["choices"] if row else []
            for choice in choices:
                if choice["item"] == payload["item"] and choice["field"] == payload["field"]:
                    item = next((item for item in shop.items() if item["key"] == choice["item"]), None)
                    if item is None:
                        break
                    result = shop.card(item, choice["field"])
                    shop.record(result)
                    return result
        return reply("That choice is no longer current.")

    def turn(self, shop, message, photo=None):
        from picture import label, model_jpeg

        if not isinstance(message, str) or len(message) > MAX_TURN or not (message.strip() or photo):
            raise ValueError("Invalid message")
        if PRIVACY.search(message):
            with shop.transaction():
                shop.supersede()
                result = reply("Use shop details only. Remove contact or login information and try again.")
                shop.record(result)
            return result
        pixels = photo
        if photo is None:
            previous = shop.db.execute("SELECT response FROM turn ORDER BY id DESC LIMIT 1").fetchone()
            photo = json.loads(previous["response"]).get("attachment") if previous else None
            if photo:
                saved = shop.db.execute("SELECT bytes FROM upload WHERE id=?", (photo,)).fetchone()
                pixels = saved["bytes"] if saved else None
        context = shop.context() if not isinstance(photo, bytes) else {}
        context["practice_references_in_message"] = re.findall(r"\b(?:price|listing):[0-9]+\b", message, re.I)
        send(self.server.brain, dict(request=message, context=context,
                                    image=base64.b64encode(model_jpeg(pixels)).decode("ascii") if pixels else None))
        proposed = receive(self.server.brain)
        visible_label = ""
        if (pixels and proposed.get("operation") == "preview_listing" and proposed["name"]
                and not mention(message, proposed["name"])):
            visible_label = label(pixels)
            if not mention(visible_label, proposed["name"]):
                visible_label = label(pixels, "6")
        return shop.turn(message, proposed, photo, visible_label)

    def upload(self, shop):
        from picture import webp

        text = ""
        if self.headers.get_content_type() == "application/json":
            payload = json.loads(self.data(4 * ((MAX_IMAGE + 2) // 3) + 8192, "application/json"))
            if type(payload) is not dict or set(payload) != {"text", "photo"}:
                raise ValueError("Invalid upload")
            text = payload["text"]
            data = base64.b64decode(payload["photo"], validate=True)
        else:
            data = self.data(MAX_IMAGE, "image/jpeg")
        if len(data) > MAX_IMAGE:
            raise ValueError("Photo too large")
        if not data.startswith(b"\xff\xd8\xff"):
            raise ValueError("JPEG required")
        return self.turn(shop, text, webp(data))


def child(browser_origin):
    # Descriptors 0 and 1 were opened by the launcher. There are no network routes
    # in the child namespace and no host user directories in its filesystem.
    with socket.socket(fileno=0) as brain, brain.makefile("rwb") as stream:
        with Page(socket.socket(fileno=1), stream, Path("/practice"), browser_origin) as server:
            server.serve_forever()


def launch(snapshot, port, brain, browser_origin):
    snapshot = snapshot.absolute()
    allowed = {"manifest.json", "practice.sqlite3", "practice.sqlite3-journal", "practice.sqlite3-wal",
               "practice.sqlite3-shm"}
    if (snapshot != snapshot.resolve() or snapshot.stat().st_mode & 0o777 != 0o700
            or snapshot.stat().st_uid != os.getuid()
            or any(path.name not in allowed or path.is_symlink() or not path.is_file()
                   or path.stat().st_nlink != 1 or path.stat().st_uid != os.getuid()
                   or path.stat().st_mode & 0o077 for path in snapshot.iterdir())
            or not (snapshot / "manifest.json").is_file() or not (snapshot / "practice.sqlite3").is_file()):
        raise ValueError("Use a dedicated mode-700 practice snapshot.")
    os.umask(0o077)
    command = [
        "/usr/bin/bwrap", "--unshare-user", "--unshare-net", "--unshare-pid", "--unshare-ipc",
        "--disable-userns", "--cap-drop", "ALL", "--die-with-parent", "--clearenv", "--setenv", "LC_ALL", "C.UTF-8",
        "--ro-bind", "/usr", "/usr", "--ro-bind", "/lib", "/lib", "--ro-bind", "/lib64", "/lib64",
        "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
        "--ro-bind", str(HERE), "/app", "--bind", str(snapshot), "/practice", "--chdir", "/app",
        "/usr/bin/python3", "-IB", "/app/entry.py", browser_origin or "",
    ]
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", port))
        listener.listen(8)
        parent, worker = socket.socketpair()
        with parent, worker:
            process = subprocess.Popen(command, stdin=worker, stdout=listener, env={"PATH": "/usr/bin:/bin"})
            worker.close()
            listener.close()
            try:
                print(f"Practice page on http://127.0.0.1:{port}/", file=sys.stderr, flush=True)
                broker(parent, brain)
            except KeyboardInterrupt:
                pass
            finally:
                if process.poll() is None:
                    process.terminate()
                result = process.wait()
            return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--brain", choices=BRAIN_NAMES, default="qwen")
    parser.add_argument("--browser-origin", type=https_origin,
                        help="Exact approved HTTPS origin for the existing private reverse proxy")
    options = parser.parse_args()
    if not 1024 <= options.port <= 65535:
        parser.error("Use an unprivileged loopback port.")
    raise SystemExit(launch(options.snapshot, options.port, options.brain, options.browser_origin))
