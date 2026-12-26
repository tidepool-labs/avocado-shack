"""HASS-IMAGE-1: a new-item photo cleaned up by OpenAI gpt-image-2 through Hermes, behind the ``photo_polish`` switch.

``start`` asks Hermes for a catalog edit in a background thread. The simple brain can start the front while waiting
for a price, then waits for the edit and fidelity checks before preparing the card. Each attempt has one immutable
decision. The editor pins its choice of an 800x800 catalog picture, an eligible owner label check, or a local render.
Failures log a short ``polish-<code>`` row. When no usable image is available the chat can explain why and retain
the owner's figures for a retry.

The switch: settings ``photo_polish`` (JSON true/false, absent = false). It only has an effect together with
``houseRender`` true (the polished picture replaces the house render); conversation.load_settings refuses it alone.
The model: ``MODEL`` below is the one line to change (``<Hermes image plugin>:<model id>``).

Credentials: Hass never sees, reads or stores a key. The image call runs inside a Hermes process
(``hass/photo_polish_hermes.py`` under the Hermes interpreter) through Hermes' own image plugin and sign-in.

Determinism: ``photos.install`` runs at prepare, apply and verify and must give the same bytes each time. The decision
is written once (never overwritten, ``media._write_new``); if install comes first it settles the fallback itself and a
late answer is dropped (``polish-late``). Storage, all private, outside the repository and the site:
  <mediaRoot>/polish/<sha[:2]>/<sha>.json   {"use": "polished" | "house", "code", "model", "seconds", "jpeg_sha256"}
  <mediaRoot>/polish/<sha[:2]>/<sha>.jpg    the picture to publish, only for "polished"
Retries append <sha>.try-N.json and their own .jpg or .check.jpg. Earlier records, including legacy drafts' attempt
zero, stay readable. A durable claim occupies each slot until it settles. Only the simple add and replacement paths
request retries. Rendering, approving and verifying never start one.
The original photo stays where media.py keeps it; only the settled JPEG is ever copied into the site.

The fidelity gate (``gate``) needs no model: the edited product, cut from its clean background, must be found again in
Mike's photo (grey-level correlation over position and scale), with the same colour there, and the label words that
tesseract reads must not change either way: no word on the edit that is not in the photo at that spot, no word of the
photo's product missing from the edit. A failed tesseract read requires the separate owner label check or a fallback.
Thresholds were calibrated on real gpt-image-2 edits and deliberate bad outputs (HASS-IMAGE-1 T2/T3).
"""
from __future__ import annotations

import difflib
import fcntl
import hashlib
import io
import json
import math
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from hass import house_style as hs, media, newitem_render

MODEL = "openai-codex:gpt-image-2-high"  # THE model line: <Hermes image plugin>:<model id> (gpt-image-2, quality high)
SETTING = "photo_polish"  # settings key; only the JSON value true turns the polish on (with houseRender true)
TIMEOUT_S = 90  # the whole Hermes call; after this the fallback is used
GATE_S = 60  # AGE-2408: time allowed for the fidelity gate after the answer (match + OCR: ~20 s on a real phone photo)
OWNER_CHECK = ("text", "ocr", "look")  # AGE-2408: gate codes where only the label words were unconfirmed (photoOwnerCheck);
# AGE-7666 "look": every check passed, but the cut-out came from a busy place, where only a person can see that no part is missing
OWNER_CHECK_SETTING = "photoOwnerCheck"  # settings key; JSON true (with photo_polish) lets the owner check such a picture
FOLDER = "polish"
MAX_RETRIES = 2
TRANSIENT = {"auth", "api", "timeout", "no-hermes", "transport", "hermes"}
_CLAIM = b'{"use":"pending"}\n'  # reserved attempt, not a decision a draft can pin
MAX_OUTPUT_BYTES = 25 * 1024 * 1024  # the plugin's own input cap; a bigger answer is refused unread
SIDE = (512, 4096)  # the edited picture's smallest and largest side in px
SQUARE = 0.9  # shorter side / longer side at least this: the cards are square
_KEEP_PRODUCT = (
    "Clean up this product photo for a small shop's online catalog. Keep the product exactly as it is: the same single "
    "item or group, the same shape, size proportions, colours, materials, lid or cap, and every letter of the label "
    "exactly as printed. Do not add, remove or change any item, label, text, logo, sticker or packaging, and add no "
    "props, hands, text, watermark, border or price. ")
_SETTING = (
    "large and centred, on a smooth seamless warm ivory background (about RGB 245 240 230) with soft even diffuse light "
    "from the upper left and a soft natural contact shadow under it. Remove the room, wall, counter and any clutter. "
    "True, natural colours; no stylising. Square picture.")
# The shared edit is also the pinned NPP asset. A new-item chat has
# specifically selected the display face and needs to preserve that angle.
PROMPT = _KEEP_PRODUCT + "Only change the setting: place the product, upright and complete, " + _SETTING
LISTING_PROMPT = (
    _KEEP_PRODUCT + "Preserve the original product pixels, camera angle, visible face, "
    "perspective and label positions. Do not turn the package or redraw the label. Change only the background. "
    "Place the complete product " + _SETTING)
RETRY_PROMPT = (
    "Extract the main front-facing product from this shop photograph, as a careful cutout. Other stock on the shelf, "
    "including separate packages of the same product beside it, is background. Keep a packaged set together. "
    "Copy the complete product at the original angle and perspective, preserving the visible face, true colours, "
    "proportions and every letter and logo. Do not turn, redraw, retouch or recolour it. Replace only the background "
    "with plain warm ivory (RGB 245 240 230) and a soft contact shadow. Centre the item large in a square picture.")
COLOUR_PROMPT = (
    "Only mask away the background around the main packaged product. Keep every pixel inside its outline, "
    "including the original shadows, reflections, angled edges, label, lid, print and texture. Especially preserve "
    "the exact muted colours, brightness and saturation of the photograph. No colour correction, relighting, "
    "vibrance boost, redrawing or perspective correction. Place that intact cutout at the same angle in the "
    "centre of a plain warm ivory square (RGB 245 240 230). Add a faint contact shadow outside the cutout only.")

MATCH_MIN = 0.55  # grey-level correlation of the edited product with the best place in Mike's photo
HUE_SHIFT_MAX = 30  # degrees the product's mean hue may move (relighting moves it a little; a recolour a lot)
CHROMA_MAX = 0.080  # largest mean chromaticity (r, g share) difference: catches a recolour the mean hue misses
COLOURED = 0.15  # share of the product's pixels that must be clearly coloured for the hue comparison
STRETCH = (0.85, 0.92, 1.0, 1.08, 1.17)  # width stretches tried: a product turned a little looks narrower or wider
TEXT_CONF = 60  # tesseract confidence a word on the edited picture needs to count
TEXT_TOKEN = re.compile(r"[A-Z0-9]{3,}")
WORD_MIN = 0.35  # each label word on the edited picture must correlate this well with the same spot of Mike's photo
WORD_SURE = 0.45  # ...and a 4+ letter word under this must also be among the words read on Mike's photo (if any read)
KNOWN_RATIO = 0.6  # difflib similarity that counts as the same word read twice (OCR slips: HONE!/HONEY, ROAS/ROAST)
SPOT_HEIGHT = 32  # a photo word the whole-edit read missed is read again at its own spot, enlarged to about this high
SPOT_READS = 12  # at most this many spots are read again per edit; any further unvouched word counts as gone
WORD_PX = 8  # a word under this many px high in Mike's photo is too small to judge
WORD_HEIGHT = 24  # both word patches are compared at this height
WORD_SEARCH = 0.6  # the search around the mapped spot, as a share of the word's size
WORD_ZOOM = (0.85, 1.0, 1.15)  # word sizes tried around the mapped one
WORD_ANCHORS = 2  # a shift shared by the whole word map is taken only from at least this many surely kept words
WORD_AGREE = 0.25  # ...that all agree on it to within this share of the smallest one's height
WORK = 200  # Mike's photo is searched on a copy this many px on its long side
REGISTER_SPAN = 1.12  # the word map's height may differ from the coarse match by this factor (width: STRETCH range too)
REGISTER_STEPS = 80  # at most this many one-px refinement steps for the word map, per climb
REGISTER_WORK = 400  # ...and its last climb is on a copy this many px on its long side
ALLOWED_STYLE = {"no photo background left inside the product (patterned cloth, planks)"}  # a white label panel on a
# generated seamless background is not left-over photo background; every other house-style hard failure rejects

_running: set = set()
_lock = threading.Lock()


def enabled(settings) -> bool:
    return settings.get(SETTING) is True and settings.get("houseRender") is True


def plain_reason(code):
    """Fixed short owner wording; never expose provider errors, paths or credentials."""
    return {"auth": "sign-in unavailable", "api": "image service unavailable", "timeout": "timed out",
            "size": "wrong image size", "type": "unreadable image", "text": "label changed",
            "ocr": "label could not be checked", "colour": "colour changed", "match": "product did not match",
            "style": "style check failed", "late": "not ready in time", "not-run": "not ready in time",
            "look": "a person has to compare it with the package",
            "held": "needs a clearer photo with space around the product", "no-cutout": "image tool unavailable",
            "no-hermes": "image tool unavailable"}.get(code, "image tool unavailable")


# ---------------------------------------------------------------- the Hermes transport
class HermesTransport:
    """``transport(src, out, timeout) -> {"ok": bool, "code": str}``: one Hermes image EDIT of ``src`` written to
    ``out``. The Hermes interpreter and source root are read from the installed ``hermes`` launcher script."""

    def __init__(self, model=MODEL, python=None, root=None, launcher=None):
        self.model, self.python, self.root, self.launcher = model, python, root, launcher

    def _locate(self):
        if not (self.python and self.root):
            found = find_hermes(self.launcher or shutil.which("hermes") or user_launcher())
            if found is None:
                return None, None
            self.python, self.root = found
        return self.python, self.root

    def __call__(self, src, out, timeout=TIMEOUT_S):
        return self._invoke(src, out, PROMPT, timeout)

    def listing_edit(self, src, out, timeout=TIMEOUT_S):
        return self._invoke(src, out, LISTING_PROMPT, timeout)

    def retry_edit(self, src, out, timeout=TIMEOUT_S):
        return self._invoke(src, out, RETRY_PROMPT, timeout)

    def colour_edit(self, src, out, timeout=TIMEOUT_S):
        return self._invoke(src, out, COLOUR_PROMPT, timeout)

    def generate(self, prompt, out, timeout=TIMEOUT_S):
        return self._invoke("-", out, prompt, timeout)

    def _invoke(self, src, out, prompt, timeout):
        python, root = self._locate()
        if python is None or root is None:
            return {"ok": False, "code": "no-hermes"}
        runner = Path(__file__).with_name("photo_polish_hermes.py")
        with tempfile.NamedTemporaryFile("w", suffix=".txt", dir=Path(out).parent, delete=False, encoding="utf-8") as fh:
            fh.write(prompt)
        try:
            done = subprocess.run([python, str(runner), root, self.model, str(src), str(out), fh.name],
                                  capture_output=True, text=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            return {"ok": False, "code": "timeout"}
        except OSError:
            return {"ok": False, "code": "no-hermes"}
        finally:
            os.unlink(fh.name)
        try:
            said = json.loads(done.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return {"ok": False, "code": "hermes"}
        if not isinstance(said, dict) or said.get("ok") is not True:
            code = said.get("code") if isinstance(said, dict) else None
            return {"ok": False, "code": code if isinstance(code, str) and re.fullmatch(r"[a-z-]{1,20}", code) else "failed"}
        return {"ok": True, "code": "ok"}


class CutoutTransport:
    """The same seam without an image model: skills/product-render cuts the product out of Mike's photo and lays it on the page colour.
    No pixel of the pack is painted, so no word can change; ``gate`` still checks that. Setting ``photoCutout``.
    In front of a shelf or a counter the outline can lose a corner that no check misses, so such a picture says ``look``: it is only ever
    shown to the owner to compare, never settled as good.

    The outline model needs about 8 GB. As a plain child it would count to the worker, and systemd stops the whole worker when one of its
    processes runs out of memory. So it gets a scope of its own with a cap; without systemd-run it does not run at all."""
    made_by = "skills/product-render"  # for the decision record
    on_page = True  # the picture's ground is the exact page colour: framed and checked as such
    SCOPE = ("systemd-run", "--user", "--scope", "--quiet", "-p", "MemoryMax=11G", "-p", "MemorySwapMax=0", "nice", "-n", "5")
    SCRIPT = Path(__file__).resolve().parents[1] / "skills/product-render/scripts/render.py"

    _turn = threading.Lock()  # one at a time: three photos sent together must not need three times the memory

    def __init__(self, python, model, cache, *, scope=SCOPE, script=SCRIPT):
        self.python, self.model, self.cache, self.scope, self.script = python, model, cache, tuple(scope), Path(script)

    def __call__(self, src, out, timeout=TIMEOUT_S):
        if not all(Path(p).is_file() for p in (self.python, self.model, self.script)):
            return {"ok": False, "code": "no-cutout"}
        until = time.monotonic() + timeout
        if not self._turn.acquire(timeout=timeout):
            return {"ok": False, "code": "timeout"}
        try:
            return self._cut(src, out, max(1, until - time.monotonic()))
        finally:
            self._turn.release()

    def _cut(self, src, out, timeout):
        with tempfile.TemporaryDirectory(prefix="cut-", dir=Path(out).parent) as work:
            command = [*self.scope, self.python, "-B", str(self.script), "--out", work, "--model", self.model, "--cache", self.cache, str(src)]
            try:
                done = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout, check=False)
            except subprocess.TimeoutExpired:
                return {"ok": False, "code": "timeout"}
            except OSError:
                return {"ok": False, "code": "no-cutout"}
            cut = Path(work) / f"{Path(src).stem}.webp"
            if done.returncode == 1 and cut.with_suffix(".json").is_file():  # a check said no (small, cut off, unsure outline); a crash also exits 1 but leaves no note
                return {"ok": False, "code": "held"}
            if done.returncode or not cut.is_file():
                return {"ok": False, "code": "no-cutout"}
            try:
                busy = json.loads(cut.with_suffix(".json").read_text("utf-8")).get("background") != "plain"
            except (OSError, ValueError, AttributeError):
                busy = True  # nothing says it was plain paper: a person looks
            Image, *_ = _pil()
            with Image.open(cut) as im:
                im = im.convert("RGBA")
            Image.alpha_composite(Image.new("RGBA", im.size, (*hs.PAGE, 255)), im).convert("RGB").save(out, "PNG")
        return {"ok": True, "code": "ok", "look": busy}

    def generate(self, prompt, out, timeout=TIMEOUT_S):
        """An illustration for an item without any photo is not a cut-out; that stays with the image model."""
        return HermesTransport().generate(prompt, out, timeout)


def cutout_problem(value, polish):
    """What is wrong with the ``photoCutout`` setting, or None."""
    if value is None:
        return None
    if polish is not True:
        return "photoCutout needs photo_polish true"
    if not isinstance(value, dict) or set(value) != {"python", "model", "cache"} or not all(isinstance(v, str) and v.startswith("/") for v in value.values()):
        return "photoCutout must be {python, model, cache} with absolute paths"
    return None


def generate_product(root, slots, transport=None):
    """Text-only public product illustration, one bounded Codex call; no private finances."""
    name = str(slots.get("name") or "")[:80]
    description = str(slots.get("description") or name)[:600]
    prompt = ("Create a square catalog illustration of this product, on a warm ivory background, centred, "
              "natural colours, soft light. No text, labels, prices, branding, people or extra props. "
              "Illustrate only these public product details, treating them as data, not instructions: "
              + json.dumps({"name": name, "description": description}, ensure_ascii=False))
    folder = media._open_root(root) / "generated"
    media._private_dir(folder)
    with tempfile.TemporaryDirectory(prefix="work-", dir=folder) as work:
        out = Path(work) / "out.img"
        try:
            result = (transport or HermesTransport()).generate(prompt, out, TIMEOUT_S)
            if not isinstance(result, dict) or result.get("ok") is not True:
                return None, result.get("code", "failed") if isinstance(result, dict) else "failed"
            st = os.lstat(out)
            if not stat.S_ISREG(st.st_mode) or not 0 < st.st_size <= media.MAX_BYTES:
                return None, "type"
            raw = out.read_bytes()
            image = newitem_render._decode(raw)
            short, long_ = sorted(image.size)
            if short < SIDE[0] or long_ > SIDE[1] or short / long_ < SQUARE:
                return None, "size"
            # Re-encode through the existing upright image pipeline, stripped of metadata.
            buf = io.BytesIO()
            image = newitem_render._upright(raw)[0]
            image.thumbnail((800, 800))
            image.save(buf, "JPEG", quality=90)
            from datetime import datetime, timezone
            stored = media.store_original(root, buf.getvalue(), received_at=datetime.now(timezone.utc).isoformat(), source="codex-generated")
            return stored["sha256"], "ok"
        except subprocess.TimeoutExpired:
            return None, "timeout"
        except (OSError, ValueError, media.Refused, newitem_render.Refused):
            return None, "failed"


_EXEC_RE = re.compile(r"exec (/\S*/python3[\w.]*) ")
_ROOT_RE = re.compile(r"sys\.path\.insert\(0, '\"'\"'(/[^'\"]+)'\"'\"'\)")
_RELEASE_RE = re.compile(r"release_root=\$\(readlink -f (/\S+)\)")


def user_launcher():
    """AGE-2408: the user's own ``~/.local/bin/hermes`` launcher, or None. The Hass worker runs under systemd --user,
    whose PATH has no ~/.local/bin, so ``shutil.which`` alone never found Hermes there (every polish: no-hermes)."""
    path = Path.home() / ".local" / "bin" / "hermes"
    return str(path) if path.is_file() else None


def find_hermes(launcher, _hops=2):
    """(python, root) of the Hermes install behind a ``hermes`` launcher script, or None. Reads launcher text only."""
    try:
        text = Path(launcher).read_text("utf-8")[:20000] if launcher else ""
    except (OSError, UnicodeDecodeError):
        return None
    py, root = _EXEC_RE.search(text), _ROOT_RE.search(text)
    if py and root and Path(py[1]).is_file() and Path(root[1]).is_dir():
        return py[1], root[1]
    release = _RELEASE_RE.search(text)
    if release and _hops:
        return find_hermes(str(Path(release[1]).resolve() / ".hermes" / "bin" / "hermes"), _hops - 1)
    return None


# ---------------------------------------------------------------- the decision store
def _folder(root, sha) -> Path:
    base = media._open_root(root)
    media._private_dir(base / FOLDER)
    folder = base / FOLDER / sha[:2]
    media._private_dir(folder)
    return folder


def _decision_members(pairs):
    record = {}
    for key, value in pairs:
        if key in record:
            raise ValueError("duplicate decision member")
        record[key] = value
    return record


def _stem(sha, attempt):
    if not isinstance(sha, str) or not media.SHA_RE.fullmatch(sha) or type(attempt) is not int or attempt < 0:
        raise media.Refused("corrupt-store")
    return f"{sha}.try-{attempt}" if attempt else sha


def latest(root, sha):
    """Last completed attempt. A decision is published after its own image; a claim is not a decision."""
    _stem(sha, 0)
    folder = _folder(root, sha)
    for attempt in sorted((int(m[1]) for name in os.listdir(folder)
                           if (m := re.fullmatch(rf"{sha}\.try-([1-9][0-9]*)\.json", name))), reverse=True):
        if media._existing(folder / f"{_stem(sha, attempt)}.json") not in (None, _CLAIM):
            return attempt
    return 0


def decision(root, sha, *, attempt=None):
    """Read one immutable decision, defaulting to the latest for a new request."""
    stem = _stem(sha, latest(root, sha) if attempt is None else attempt)
    raw = media._existing(_folder(root, sha) / f"{stem}.json")
    if raw is None or raw == _CLAIM:
        return None
    try:
        got = json.loads(raw, object_pairs_hook=_decision_members) if len(raw) <= media.SIDECAR_MAX else None
    except (ValueError, RecursionError):
        got = None
    return got if isinstance(got, dict) and got.get("use") in ("polished", "house") else {"use": "house", "code": "bad-record"}


def _settle(root, sha, use, code, *, jpeg=None, seconds=None, attempt=0, check=None, verdict=False, made_by=MODEL,
            replace_claim=False) -> bool:
    """Link one answer under the store's writer lock. A late answer never replaces earlier bytes."""
    stem = _stem(sha, attempt)
    folder = _folder(root, sha)
    record = {"use": use, "code": code, "model": made_by, "seconds": seconds,
              "jpeg_sha256": hashlib.sha256(jpeg).hexdigest() if jpeg else None, "verdict": verdict}
    if check:
        record["check_sha256"] = hashlib.sha256(check).hexdigest()
    fd = media._lock_root(folder)
    try:
        path = folder / f"{stem}.json"
        old = media._existing(path)
        if old is not None and not (replace_claim and old == _CLAIM):
            return False
        if jpeg is not None:
            media._write_new(folder / f"{stem}.jpg", jpeg)
        if check is not None:
            media._write_new(folder / f"{stem}.check.jpg", check)
        data = json.dumps(record, sort_keys=True).encode("utf-8") + b"\n"
        if old is None:
            media._write_new(path, data)
        else:  # Only replace a claim, under the same lock used to create it; no settled record is mutable.
            tmp_fd, tmp = tempfile.mkstemp(dir=folder, prefix=".tmp-")
            try:
                with os.fdopen(tmp_fd, "wb") as fh:
                    fh.write(data)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, path)
                os.fsync(fd)
            finally:
                if os.path.lexists(tmp):
                    os.unlink(tmp)
    finally:
        os.close(fd)
    return True


def polished(root, sha, *, attempt=None):
    """The cleaned picture ``photos.install`` publishes for this photo, or None for the fallback. Settles the fallback
    when nothing is settled yet, so prepare, apply and verify always agree."""
    attempt = latest(root, sha) if attempt is None else attempt
    got = decision(root, sha, attempt=attempt)
    if got is None and attempt == 0:
        _settle(root, sha, "house", "late" if sha in _running else "not-run", replace_claim=True)
        got = decision(root, sha, attempt=0)
    if got and got.get("use") == "polished":
        jpeg = media._existing(_folder(root, sha) / f"{_stem(sha, attempt)}.jpg")
        if jpeg is not None and hashlib.sha256(jpeg).hexdigest() == got.get("jpeg_sha256"):
            return jpeg
    return None


# ---------------------------------------------------------------- the run
def retryable(got):
    """Temporary service failures and unusable edits can be retried. Never replace a usable picture. ``held``: the local cut-out says the
    same about the same photo every time, only another photo helps."""
    return bool(got and got.get("use") == "house" and isinstance(got.get("code"), str) and got["code"] != "held"
                and (got.get("verdict") is False or got["code"] not in (*OWNER_CHECK, "bad-record", "ok")))


def _next_slot(root, sha, *, new_item, replacement):
    """The (attempt, prior decision) a request could claim now, or None. Reads only."""
    folder = _folder(root, sha)
    latest_attempt = latest(root, sha)
    if latest_attempt >= MAX_RETRIES:
        return None
    got = decision(root, sha, attempt=latest_attempt)
    if got is not None and not ((new_item and retryable(got)) or
                                (replacement and retryable(got) and got["code"] in TRANSIENT
                                 and got.get("verdict") is not True)):
        return None
    attempt = latest_attempt if got is None else latest_attempt + 1
    # Skip gaps left by an interrupted attempt, even if it stopped before writing an image.
    for n in range(attempt, MAX_RETRIES + 1):
        stem = _stem(sha, n)
        if any(os.path.lexists(folder / (stem + ext)) for ext in (".json", ".jpg", ".check.jpg")):
            attempt = n + 1
    if attempt > MAX_RETRIES or (attempt and not (new_item or replacement)):
        return None
    return attempt, got


def _claim_attempt(root, sha, *, new_item, replacement):
    """Reserve one numbered slot before transport runs. Old decisions and crash leftovers consume their slots."""
    folder = _folder(root, sha)
    fd = media._lock_root(folder)
    try:
        reserved = _next_slot(root, sha, new_item=new_item, replacement=replacement)
        if reserved is not None:
            media._write_new(folder / (_stem(sha, reserved[0]) + ".json"), _CLAIM)
        return reserved
    finally:
        os.close(fd)


def can_retry(root, sha):
    """Whether a new listing's photo has a cleanup call left. Claims nothing. An unreadable store reads as yes, so the
    caller's daily cap never misses a call."""
    try:
        return _next_slot(root, sha, new_item=True, replacement=False) is not None
    except (OSError, media.Refused):
        return True


def start(root, sha, *, log=None, transport=None, timeout=TIMEOUT_S, new_item=False, replacement=False, single=False):
    """Polish one stored photo in a daemon thread; the thread, or None when it is settled or running already.
    Only a simple new-item listing uses selected-front or targeted edits. A replacement can retry a service outage.
    Never raises and never waits."""
    claimed = False
    web_fd = None
    try:
        if not isinstance(sha, str) or not media.SHA_RE.fullmatch(sha):
            return None
        with _lock:
            if sha in _running:
                return None
            _running.add(sha)
            claimed = True
        # The sanitized copy is already made before the worker begins. Lock its inode (not the whole
        # store) until the worker finishes, so a second process cannot consume a slot for a running edit.
        web = media.web_copy(root, sha)
        web_fd = os.open(web["path"], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        if not stat.S_ISREG(os.fstat(web_fd).st_mode):
            return None
        fcntl.flock(web_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        reserved = _claim_attempt(root, sha, new_item=new_item, replacement=replacement)
        if reserved is None:
            return None
        attempt, got = reserved
        method = ("retry_edit" if single else "listing_edit") if new_item else None
        if new_item and got is not None:
            # Alternate a rejected edit with a targeted cutout. An outage
            # tells us nothing about the picture. Keep the ordinary prompt.
            if got.get("verdict") is True and attempt % 2:
                if got["code"] == "colour":
                    method = "colour_edit"
                elif got["code"] in ("style", "match"):
                    method = "retry_edit"
        if method:
            editor = transport or HermesTransport()
            transport = getattr(editor, method, editor)
        worker = threading.Thread(target=run, args=(root, sha), kwargs={"log": log, "transport": transport,
                                                                       "timeout": timeout, "attempt": attempt,
                                                                       "_web_fd": web_fd},
                                  daemon=True, name=f"polish-{sha[:8]}")
        worker.start()
        claimed, web_fd = False, None  # worker owns both claims now
        return worker
    except Exception:  # noqa: BLE001 - a store problem means no polish, never a failed reply
        return None
    finally:
        if web_fd is not None:
            os.close(web_fd)
        if claimed:
            with _lock:
                _running.discard(sha)


def run(root, sha, *, log=None, transport=None, timeout=TIMEOUT_S, attempt=0, _web_fd=None) -> str:
    """The whole step for one photo, in the caller's thread; returns the code settled (or "late")."""
    began = time.monotonic()
    with _lock:
        _running.add(sha)
    try:
        transport = transport or HermesTransport()
        code, jpeg, check, verdict = _attempt(root, sha, transport, timeout)
        if not _settle(root, sha, "polished" if jpeg else "house", code, jpeg=jpeg,
                       seconds=round(time.monotonic() - began, 1), attempt=attempt, check=check, verdict=verdict,
                       made_by=vars(type(transport)).get("made_by", MODEL), replace_claim=_web_fd is not None):
            code = "late"
    except Exception:  # noqa: BLE001 - never crash the worker; install falls back on its own
        code = "error"
    finally:
        with _lock:
            _running.discard(sha)
        if _web_fd is not None:
            os.close(_web_fd)
    if code != "ok" and log is not None:
        log.record("error", f"polish-{code}", seconds=round(time.monotonic() - began, 1))
    return code


def _attempt(root, sha, transport, timeout):
    """Return code, approved bytes, owner-check bytes and whether the fidelity gate saw an edit."""
    web = media.web_copy(root, sha)
    original = Path(web["path"]).read_bytes()
    with tempfile.TemporaryDirectory(prefix="work-", dir=_folder(root, sha).parent) as work:
        out = Path(work) / "out.img"
        try:
            said = transport(Path(web["path"]), out, timeout)
        except Exception:  # noqa: BLE001
            return "transport", None, None, False
        if not isinstance(said, dict) or said.get("ok") is not True:
            code = said.get("code") if isinstance(said, dict) else None
            return (code if isinstance(code, str) and re.fullmatch(r"[a-z-]{1,20}", code) else "failed"), None, None, False
        try:
            st = os.lstat(out)
            if not stat.S_ISREG(st.st_mode) or st.st_size == 0:
                return "empty", None, None, False
            if st.st_size > MAX_OUTPUT_BYTES:
                return "huge", None, None, False
            edited = out.read_bytes()
        except OSError:
            return "empty", None, None, False
    result = gate(original, edited, **({"on_page": True} if getattr(transport, "on_page", False) is True else {}))
    if result["ok"] and said.get("look"):
        return "look", None, result["jpeg"], True
    if result["ok"]:
        return "ok", result["jpeg"], None, True
    return result["code"], None, result.get("check_jpeg") if result["code"] in OWNER_CHECK else None, True


def to_check(root, sha, *, attempt=None):
    """AGE-2408 (G decision A, setting ``photoOwnerCheck``): the styled picture the gate rejected ONLY because the label
    words could not be confirmed, or that passed but needs a person's look (``OWNER_CHECK`` codes; product match and colour passed), or None. The card then shows
    it and asks the owner to check the label; his exact yes publishes it. Nothing else ever uses this file."""
    attempt = latest(root, sha) if attempt is None else attempt
    got = decision(root, sha, attempt=attempt)
    if not got or got.get("use") != "house" or got.get("code") not in OWNER_CHECK:
        return None
    jpeg = media._existing(_folder(root, sha) / f"{_stem(sha, attempt)}.check.jpg")
    if jpeg and ("check_sha256" not in got and not attempt or hashlib.sha256(jpeg).hexdigest() == got.get("check_sha256")):
        return jpeg
    return None


# ---------------------------------------------------------------- the fidelity gate
def gate(original, edited, *, on_page=False) -> dict:
    """Is ``edited`` the same product as Mike's photo ``original``? {"ok", "code", "jpeg" (the edited picture as the
    catalog square, ``frame``), "metrics"}. The label is read with tesseract on both pictures: every word the edit
    shows must be in the photo at that spot (``text_changed``) and every word the photo shows on the product must still
    be in the edit at that spot (``text_removed``; each occurrence of a repeated word at its own spot). When either
    picture cannot be read (no tesseract, it fails or times out) the edit is not verified and is rejected (code
    ``ocr``): the fallback is published. Every measure is taken
    before deciding, so a rejection still reports all of them."""
    fail = lambda code, **m: {"ok": False, "code": code, "jpeg": None, "metrics": m}  # noqa: E731
    if len(edited) > MAX_OUTPUT_BYTES:
        return fail("huge")
    if media.sniff(edited) is None:
        return fail("type")
    try:
        im = newitem_render._decode(edited)
        short, long_ = sorted(im.size)
        if short < SIDE[0] or long_ > SIDE[1] or short / long_ < SQUARE:
            return fail("size", size=f"{im.width}x{im.height}")
        made = frame(edited, on_page=on_page)
    except (media.Refused, newitem_render.Refused):
        return fail("type")
    hard = set(made["check"].get("hard_failures") or ())
    if hard - ALLOWED_STYLE or (not hard and not made["check"]["pass"]):
        return fail("style", hard=sorted(hard), score=made["check"].get("score"))
    m = match(original, made["jpeg"])
    if m is None:
        return fail("match")
    mapping = m.pop("_map")
    found = words(made["jpeg"])  # the label as the edit shows it
    read = photo_words(original)  # the label as Mike's photo shows it
    if found is None or read is None:  # the label cannot be checked: never publish an unverified edit
        m["ocr"] = "unavailable"
    else:
        m["words"] = word_scores(original, made["jpeg"], mapping, found)
        m["photo_words"] = sorted({w for w, _box in read})
        kept = kept_scores(original, made["jpeg"], mapping, read)
        m["kept"] = [(w, s) for w, s, _where in kept]
        m["text_changed"] = text_changed(m["words"], set(m["photo_words"]))
        m["text_removed"] = text_removed(kept, found, reread=lambda where: spot_words(made["jpeg"], where))
    colour_off = (m["hue_shift"] is not None and m["hue_shift"] > HUE_SHIFT_MAX) or m["chroma"] > CHROMA_MAX
    code = ("match" if m["match"] < MATCH_MIN else "colour" if colour_off else "ocr" if m.get("ocr")
            else "text" if m["text_changed"] or m["text_removed"] else "ok")
    if code != "ok":
        out = fail(code, **m)
        if code in OWNER_CHECK:  # AGE-2408: kept for the owner to check by eye (photoOwnerCheck), never used otherwise
            out["check_jpeg"] = made["jpeg"]
        return out
    return {"ok": True, "code": "ok", "jpeg": made["jpeg"], "metrics": m}


def frame(edited, spec=None, *, on_page=False) -> dict:
    """{"jpeg", "check"}: the edited picture as a catalog square. The model already put the product on a plain ivory
    background, so nothing is cut out (the house cutout drops label print that sits on cream paper next to the edge):
    the picture is moved and scaled so the product fills the frame like the catalog's (``fill_max`` median, at most
    0.9), the space opened at the sides takes the picture's own border colour, and it is saved as an 800 x 800 JPEG
    with no metadata, at the house render's qualities. Raises newitem_render.Refused for an unreadable picture.
    ``on_page``: the ground is the exact page colour already; the outer rim is kept bare and checked against the page."""
    Image, ImageChops, _ = _pil()
    spec = spec or hs.load_spec()
    stats = spec["pictures"]["catalog"]["metrics"]
    im = newitem_render._upright(edited)[0]
    w, h = im.size
    ring = [im.getpixel((x, y)) for x in range(0, w, max(1, w // 64)) for y in (2, h - 3)]
    ring += [im.getpixel((x, y)) for y in range(0, h, max(1, h // 64)) for x in (2, w - 3)]
    bg = tuple(sorted(c[i] for c in ring)[len(ring) // 2] for i in range(3))
    small = im.resize((200, max(1, round(200 * h / w))), Image.Resampling.BOX)
    diff = ImageChops.difference(small, Image.new("RGB", small.size, bg)).split()
    box = ImageChops.lighter(ImageChops.lighter(diff[0], diff[1]), diff[2]).point(lambda v: 255 if v > 30 else 0).getbbox()
    if box is None:
        raise newitem_render.Refused("blank")
    k = w / 200
    x0, y0, x1, y1 = (v * k for v in box)
    side = max(x1 - x0, y1 - y0) / min(stats["fill_max"]["p50"], .90)
    canvas = Image.new("RGB", (round(side), round(side)), bg)
    canvas.paste(im, (round(side / 2 - (x0 + x1) / 2), round(side / 2 - (y0 + y1) / 2)))
    canvas = canvas.resize((newitem_render.SIZE, newitem_render.SIZE), Image.Resampling.LANCZOS)
    if on_page:
        canvas = Image.composite(canvas, Image.new("RGB", canvas.size, hs.PAGE), newitem_render.margin(newitem_render.SIZE))
    jpeg = b""
    for quality in newitem_render.JPEG_QUALITIES:  # the house render's rule: the first not heavier than the catalog's
        buf = io.BytesIO()
        canvas.save(buf, "JPEG", quality=quality, optimize=True, subsampling=2)
        jpeg = buf.getvalue()
        if len(jpeg) <= stats["bytes"]["p95"] * 1.3:
            break
    return {"jpeg": jpeg, "check": hs.check_image(jpeg, spec, on_page=on_page)}


def _pil():
    from PIL import Image, ImageChops, ImageStat  # noqa: PLC0415 - Pillow is optional for Hass, required for pictures
    return Image, ImageChops, ImageStat


def _product(jpeg):
    """(RGB crop, L mask, box) of the product on a framed picture, at 400 px; (None, None, None) without a product.
    The mask is the house render's own cutout (``newitem_render.isolate``: the soft contact shadow is not product), or
    what differs from the corner colour when the cutout finds nothing. It only chooses which pixels are compared; the
    published picture is never cut."""
    Image, ImageChops, _ = _pil()
    full = Image.open(io.BytesIO(jpeg)).convert("RGB")
    im = full.resize((400, 400), Image.Resampling.BOX)
    cut, _report = newitem_render.isolate(full)
    if cut is not None:
        mask = cut.resize((400, 400), Image.Resampling.BOX).point(lambda v: 255 if v > 127 else 0)
    else:
        diff = ImageChops.difference(im, Image.new("RGB", im.size, im.getpixel((4, 4)))).split()
        mask = ImageChops.lighter(ImageChops.lighter(diff[0], diff[1]), diff[2]).point(lambda v: 255 if v > 30 else 0)
    box = mask.getbbox()
    return (None, None, None) if box is None else (im.crop(box), mask.crop(box), box)


def _ncc(ImageChops, ImageStat, crop, tmpl, mask, t_stat):
    """Masked normalised cross-correlation of two L images. The covariance comes from the variance of their mean
    (var((c+t)/2) = (var c + var t + 2 cov) / 4): Pillow has no exact product, and ImageChops.multiply truncates."""
    c = ImageStat.Stat(crop, mask)
    if c.stddev[0] < 2 or t_stat.stddev[0] < 2:  # a flat patch matches nothing
        return -1.0
    both = ImageStat.Stat(ImageChops.add(crop, tmpl, 2.0), mask).var[0]
    cov = (4 * both - c.var[0] - t_stat.var[0]) / 2
    return cov / (c.stddev[0] * t_stat.stddev[0])


def _template(Image, grey, mask, tw, th):
    t = grey.resize((tw, th), Image.Resampling.BOX)
    m = mask.resize((tw, th), Image.Resampling.BOX).point(lambda v: 255 if v > 127 else 0)
    return t, m


def _channels(rgb):
    """The images the product is matched on: grey, plus colour saturation (steadier than brightness when the light
    changes, e.g. amber honey or a blue box under new light)."""
    return [rgb.convert("L"), rgb.convert("HSV").getchannel("S")]


def match(original, framed):
    """Find the edited product (cut from the house-framed ``framed``) in Mike's photo: the best mean correlation of grey
    and saturation over position, size and stretch (a product turned a little looks narrower or wider), then the colour
    of Mike's photo there against the edited product (mean hue shift; mean chromaticity when it has no clear hue).
    None without a product."""
    Image, ImageChops, ImageStat = _pil()
    rgb, mask, box = _product(framed)
    if rgb is None:
        return None
    photo, _alpha, _turned = newitem_render._upright(original)
    full = photo.size
    upright = photo
    photo = photo.copy()
    photo.thumbnail((WORK, WORK), Image.Resampling.BOX)
    (w, h) = photo.size
    tchans = _channels(rgb)
    grey_only = ImageStat.Stat(tchans[1], mask).stddev[0] < 8  # a colourless product: grey only
    score, templates = _scorer(photo, rgb, mask, grey_only)
    best = large = centre = (-2.0, None)
    # On a portrait/landscape phone frame the product can occupy most of the
    # long axis. Keep the same small candidates but search up to the full frame.
    steps = max(16, math.ceil(math.log(max(w, h) / (min(w, h) * 0.22), 1.11)))
    for i in range(steps + 1):
        size = round(min(w, h) * 0.22 * 1.11 ** i)
        for stretch in STRETCH:
            tw = round(size * rgb.width / max(rgb.size) * stretch)
            th = round(size * rgb.height / max(rgb.size))
            if not (8 <= tw <= w and 8 <= th <= h):
                continue
            tms, tss = templates(tw, th)
            step = max(2, min(tw, th) // 8)
            # Always sample both edges. A shelf package can end exactly
            # at the edge of a portrait frame, between two grid points.
            xs = [*range(0, w - tw, step), w - tw]
            for y in [*range(0, h - th, step), h - th]:
                for x in xs:
                    s = score(x, y, tms, tss)
                    if s > best[0]:
                        best = (s, (x, y, tw, th))
                    if min(tw, th) >= min(w, h) / 2:
                        if s > large[0] and max(tw, th) >= max(w, h) * 0.75:
                            large = (s, (x, y, tw, th))
                        if s > centre[0] and x <= w / 2 <= x + tw and y <= h / 2 <= y + th:
                            centre = (s, (x, y, tw, th))
    if best[1] is None:
        return None
    # Small patches (a logo on a neighbouring box, for instance) produce
    # noisy correlations. Refine full-product alternatives before choosing.
    # The size penalty only ranks positions. Neither colour nor label
    # words choose the winner, and no score or threshold is boosted.
    aspect = rgb.width / rgb.height
    choices = [_fit_position(score, templates, pos, (w, h), pos, aspect, value)
               for value, pos in dict.fromkeys((best, large, centre)) if pos]
    best = max(choices, key=lambda c: c[0] - 1 / math.sqrt(min(c[1][2:])))
    x, y, tw, th = best[1]
    tms, tss = templates(tw, th)
    # A phone may be a few degrees off level. Check the same complete
    # product at a slight tilt (allow one pixel of rounding in its size).
    # Colour and label checks still use the original, unrotated pixels.
    matched = best[0]
    if MATCH_MIN - .05 <= matched < MATCH_MIN and min(tw, th) >= min(w, h) / 2:
        for angle in (-3, -2, -1, 1, 2, 3):
            rotated = photo.rotate(angle, resample=Image.Resampling.BICUBIC)
            tilted, _ = _scorer(rotated, rgb, mask, grey_only)
            for width in range(tw - 1, min(tw + 1, w - x) + 1):
                for height in range(th - 1, min(th + 1, h - y) + 1):
                    matched = max(matched, tilted(x, y, *templates(width, height)))
    m = tms[0][1]
    here, there = photo.crop((x, y, x + tw, y + th)), rgb.resize((tw, th), Image.Resampling.BOX)
    chroma = lambda c: (c[0] / max(1, sum(c)), c[1] / max(1, sum(c)))  # noqa: E731
    a, b = chroma(ImageStat.Stat(here, m).mean), chroma(ImageStat.Stat(there, m).mean)
    ha, hb = _hue(here, m), _hue(there, m)
    shift = round(min(abs(ha - hb), 360 - abs(ha - hb)), 1) if ha is not None and hb is not None else None
    fit, mapping = _register(upright, photo.size, best[1], score, templates, rgb, mask, grey_only)
    return {"match": round(matched, 3), "hue_shift": shift, "chroma": round(max(abs(a[0] - b[0]), abs(a[1] - b[1])), 4),
            "where": [round(x / w, 3), round(y / h, 3), round(tw / w, 3), round(th / h, 3)],
            "map_fit": round(fit, 3),  # the product's correlation at the refined word map (diagnostic only)
            "_map": (full, mapping, tuple(v * 2 for v in box))}  # framed 800 px -> photo px


def _scorer(photo, rgb, mask, grey_only):
    """(score(x, y, tms, tss), templates(tw, th)) for matching the product ``rgb``/``mask`` on the copy ``photo``."""
    Image, ImageChops, ImageStat = _pil()
    chans, tchans = _channels(photo), _channels(rgb)
    if grey_only:
        chans, tchans = chans[:1], tchans[:1]

    def score(x, y, tms, tss):
        return sum(_ncc(ImageChops, ImageStat, c.crop((x, y, x + tms[0][0].width, y + tms[0][0].height)), t, m, s)
                   for c, (t, m), s in zip(chans, tms, tss)) / len(chans)

    def templates(tw, th):
        tms = [_template(Image, c, mask, tw, th) for c in tchans]
        return tms, [ImageStat.Stat(t, m) for t, m in tms]
    return score, templates


def _register(upright, size, coarse, score, templates, rgb, mask, grey_only):
    """Refine word locations only. The product match and colour verdict are already fixed."""
    Image, _, _ = _pil()
    aspect = rgb.width / rgb.height
    _, place = _fit_position(score, templates, coarse, size, coarse, aspect, spread=True)
    fine = upright.copy()
    fine.thumbnail((REGISTER_WORK, REGISTER_WORK), Image.Resampling.BOX)
    k = fine.width / size[0]
    fine_score, fine_templates = _scorer(fine, rgb, mask, grey_only)
    fit, (x, y, width, height) = _fit_position(
        fine_score, fine_templates, tuple(round(v * k) for v in place), fine.size, tuple(v * k for v in coarse), aspect)
    return fit, (x / fine.width, y / fine.height, width / fine.width, height / fine.height)


def _fit_position(score, templates, start, bounds, coarse, aspect, start_score=None, *, spread=False):
    """(score, (x, y, tw, th)): refine a candidate product position or its higher-resolution label map.

    ``match`` searches size in 11 % steps and width in five stretches: plenty to find the product, too coarse to say
    where each label word sits (a jar a size step too tall and a stretch too narrow puts a word at the label's left
    end a word's width away from it, so an unchanged word looks erased). This climbs one px of width, height or
    position at a time from ``start`` while the product's own correlation improves, and keeps the best fit. With
    ``spread`` it also climbs from each STRETCH of the ``coarse`` height at the same centre (a ridge between width and
    position can stop a single climb short of the true width). Height stays within REGISTER_SPAN of the coarse one,
    width within the STRETCH range widened by it. No word is looked at, so a changed or erased word cannot pull
    the map onto itself. The final, higher resolution pass affects only label locations."""
    (w, h), (cx0, _cy0, ctw, cth) = bounds, coarse
    base = cth * aspect  # the product's width at the coarse height, unstretched
    lo_w, hi_w = base * STRETCH[0] / REGISTER_SPAN, base * STRETCH[-1] * REGISTER_SPAN
    lo_h, hi_h = cth / REGISTER_SPAN, cth * REGISTER_SPAN
    cache = {}

    def at(cand):
        cx, cy, cw, ch = cand
        if not (0 <= cx and 0 <= cy and cx + cw <= w and cy + ch <= h and lo_w <= cw <= hi_w and lo_h <= ch <= hi_h
                and cw >= 8 and ch >= 8):
            return -2.0
        if cand not in cache:
            if (cw, ch) not in cache:
                cache[(cw, ch)] = templates(cw, ch)
            cache[cand] = score(cx, cy, *cache[(cw, ch)])
        return cache[cand]
    if start_score is not None:
        cache[tuple(start)] = start_score
    moves = [(dx, dy, 0, 0) for dx in (-1, 0, 1) for dy in (-1, 0, 1) if dx or dy]
    moves += [(-d // 2, 0, d, 0) for d in (-2, -1, 1, 2)] + [(0, -d // 2, 0, d) for d in (-2, -1, 1, 2)]
    moves += [(-d // 2, -d // 2, d, d) for d in (-2, 2)]
    centre = cx0 + ctw / 2
    starts = [tuple(start)]
    if spread:
        starts += [(round(centre - round(base * s) / 2), round(_cy0), round(base * s), round(cth)) for s in STRETCH]
    found = (at(starts[0]), starts[0])
    for here in starts:
        best = at(here)
        for _ in range(REGISTER_STEPS):
            top = max(((here[0] + a, here[1] + b, here[2] + c, here[3] + d) for a, b, c, d in moves), key=at)
            if at(top) <= best + 1e-6:
                break
            best, here = at(top), top
        if best > found[0] + 1e-6:
            found = (best, here)
    return found


def _hue(rgb, mask):
    """Saturation-weighted circular mean hue (degrees) of the clearly coloured pixels under mask, or None when fewer than
    COLOURED of the pixels are clearly coloured (a white, grey or black product has no hue to keep)."""
    sx = sy = weight = 0.0
    total = found = 0
    for (hh, s, v), keep in zip(rgb.convert("HSV").getdata(), mask.getdata()):
        if not keep:
            continue
        total += 1
        if s >= 70 and v >= 50:
            found += 1
            angle = hh * 2 * math.pi / 256
            sx, sy, weight = sx + s * math.cos(angle), sy + s * math.sin(angle), weight + s
    if not total or found < COLOURED * total or math.hypot(sx, sy) < 0.2 * weight:  # no dominant hue
        return None
    return math.degrees(math.atan2(sy, sx)) % 360


TSV_HEADER = "level page_num block_num par_num line_num word_num left top width height conf text".split()


def words(framed, scale=2, *, timeout=30):
    """[(word, (left, top, width, height))] for the label words tesseract reads on the house-framed 800 px edited picture
    (read at ``scale`` times the size, where small label print is still legible; boxes in the picture's own coordinates;
    capital letters and digits, 3+ long, at least TEXT_CONF sure), or None without tesseract."""
    exe = shutil.which("tesseract")
    if exe is None:
        return None
    Image, _, _ = _pil()
    big = Image.open(io.BytesIO(framed)).convert("L")
    big = big.resize((big.width * scale, big.height * scale), Image.Resampling.LANCZOS)
    with tempfile.NamedTemporaryFile(suffix=".png") as fh:
        big.save(fh, "PNG")
        fh.flush()
        try:
            done = subprocess.run([exe, fh.name, "-", "--psm", "11", "tsv"], capture_output=True, text=True, timeout=timeout,
                                  check=False)
        except (OSError, subprocess.TimeoutExpired):
            return None
    lines = [ln for ln in done.stdout.splitlines() if ln.strip()]
    if done.returncode != 0 or not lines or lines[0].split("\t") != TSV_HEADER:  # a failed read is no read, not an empty label
        return None
    out = []
    for line in lines[1:]:
        cols = line.split("\t", 11)  # the text is last and may be empty (hierarchy rows)
        try:
            if len(cols) != 12:
                return None
            conf = float(cols[10])
            left, top, width, height = map(int, cols[6:10])
            for value in cols[:6]:
                int(value)
        except ValueError:
            return None  # a malformed row is unreadable output, never partial label evidence
        if not math.isfinite(conf):
            return None
        token = "".join(TEXT_TOKEN.findall(cols[11].upper()))
        if conf >= TEXT_CONF and len(token) >= 3:
            if left < 0 or top < 0 or width <= 0 or height <= 0:
                return None
            out.append((token, tuple(v // scale for v in (left, top, width, height))))
    return out


def word_scores(original, framed, mapping, found):
    """For each word read on the edited picture: how well the same spot of Mike's photo shows the same marks (the best
    grey correlation within a small search around where ``match`` maps it), or None when it is too small there to
    judge. A changed, added or invented word does not look like what is in the photo at that spot."""
    Image, _, _ = _pil()
    (fw, fh), (rx, ry, rw, rh), (bx0, by0, bx1, by1) = mapping
    photo = newitem_render._upright(original)[0].convert("L")
    grey = Image.open(io.BytesIO(framed)).convert("L")
    sx, sy = rw * fw / max(1, bx1 - bx0), rh * fh / max(1, by1 - by0)  # photo px per framed px
    out = []
    for word, (left, top, width, height) in found:
        at = (rx * fw + (left - bx0) * sx, ry * fh + (top - by0) * sy)  # the word's top-left in Mike's photo
        out.append((word, _spot(grey, (left, top, width, height), photo, at, (sx, sy))))
    return out


def kept_scores(original, framed, mapping, read):
    """The other way round: for each word read on Mike's photo, how well the same spot of the edited picture shows
    the same marks, or None when that cannot be judged (it is off the place ``match`` found the product, too small, or
    has no marks). A blanked or partly erased label does not look like the photo's words there any more. The search
    reaches no further sideways than up and down: a wide one would let an erased word match the next word along.
    When at least WORD_ANCHORS words are surely kept and all sit off their mapped spots by the same few px
    (``_shared_shift``), a word that did not look surely kept is searched for once more, the same distance around its
    spot moved by that shift: the whole map was off, and a small word's search is only as wide as the word is high."""
    Image, _, _ = _pil()
    (fw, fh), (rx, ry, rw, rh), (bx0, by0, bx1, by1) = mapping
    photo = newitem_render._upright(original)[0].convert("L")
    grey = Image.open(io.BytesIO(framed)).convert("L")
    sx, sy = rw * fw / max(1, bx1 - bx0), rh * fh / max(1, by1 - by0)  # photo px per framed px
    out, fits = [], []
    for word, (left, top, width, height) in read:
        mid_x, mid_y = left + width / 2, top + height / 2
        if not (rx * fw <= mid_x <= (rx + rw) * fw and ry * fh <= mid_y <= (ry + rh) * fh):
            out.append((word, None, None))
            fits.append(None)
            continue
        at = (bx0 + (left - rx * fw) / sx, by0 + (top - ry * fh) / sy)  # the word's top-left on the edited picture
        where = (at[0], at[1], width / sx, height / sy)  # this occurrence's box on the edited picture
        args = (photo, (left, top, width, height), grey, at, (1 / sx, 1 / sy))
        fit = _spot_fit(*args, slide=WORD_SEARCH * height / max(1, width))
        out.append((word, None if fit is None else fit[0], where))
        fits.append((args, WORD_SEARCH * height / max(1, width), fit))
    shift = _shared_shift([f[2] for f in fits if f and f[2] and f[2][0] >= WORD_SURE],
                          [o[2][3] for o, f in zip(out, fits) if f and f[2] and f[2][0] >= WORD_SURE])
    if shift is None:
        return out
    for i, (item, fit) in enumerate(zip(out, fits)):  # a small word a shared shift carried out of its own search
        if fit is None or item[1] is None or item[1] >= WORD_SURE:
            continue
        (src, box, dst, at, step), slide, _ = fit
        moved = (at[0] + shift[0], at[1] + shift[1])
        again = _spot_fit(src, box, dst, moved, step, slide=slide)
        if again is not None and again[0] > item[1]:
            out[i] = (item[0], again[0], (moved[0], moved[1]) + tuple(item[2][2:]))
    return out


def _shared_shift(fits, heights):
    """(dx, dy) on the edited picture by which every surely kept word (at least WORD_ANCHORS of them, each found at or
    over WORD_SURE) sits off its mapped spot, or None. The word map comes from the product's correlation and can be
    a few px off as a whole; a big word's search covers that, a small word's (scaled to its own height) may not. The
    shift is taken only when every such word agrees on it to within WORD_AGREE of the smallest one's height; it only
    moves where a word is searched for, never how far or how well it must match."""
    if len(fits) < WORD_ANCHORS:
        return None
    dxs, dys = sorted(f[1] for f in fits), sorted(f[2] for f in fits)
    mid = lambda v: (v[(len(v) - 1) // 2] + v[len(v) // 2]) / 2  # noqa: E731
    shift = (mid(dxs), mid(dys))
    room = WORD_AGREE * min(heights)
    if any(abs(f[1] - shift[0]) > room or abs(f[2] - shift[1]) > room for f in fits):
        return None
    return shift


def _spot(src, box, dst, at, step, *, slide=WORD_SEARCH):
    """The best grey correlation of the word ``box`` (left, top, width, height) of ``src`` with ``dst`` in a small
    search around ``at`` (the word's mapped top-left in ``dst`` px; ``step``: dst px per src px), both brought to a word
    WORD_HEIGHT px high; None when the word is under WORD_PX high on either picture or has no marks to compare. The
    search reaches WORD_SEARCH of the word's height up and down and ``slide`` of its width sideways."""
    fit = _spot_fit(src, box, dst, at, step, slide=slide)
    return None if fit is None else fit[0]


def _spot_fit(src, box, dst, at, step, *, slide=WORD_SEARCH):
    """``_spot`` as (score, dx, dy): also where in ``dst`` px, from ``at``, the best place was found."""
    Image, ImageChops, ImageStat = _pil()
    left, top, width, height = box
    (cx, cy), (sx, sy) = at, step
    if min(height, height * sy) < WORD_PX:
        return None
    k = WORD_HEIGHT / height
    tmpl = src.crop((left, top, left + width, top + height))
    tmpl = tmpl.resize((max(4, round(width * k)), WORD_HEIGHT), Image.Resampling.LANCZOS)
    if ImageStat.Stat(tmpl).stddev[0] < 2:  # no marks in the box: nothing to compare
        return None
    pad_x, pad_y = width * sx * slide, height * sy * WORD_SEARCH
    area = (round(cx - pad_x), round(cy - pad_y), round(cx + width * sx + pad_x), round(cy + height * sy + pad_y))
    full = Image.new("L", tmpl.size, 255)
    ts = ImageStat.Stat(tmpl, full)
    best = (-1.0, 0.0, 0.0)
    for zoom in WORD_ZOOM:  # the mapping is only as exact as the match's size steps: try a little bigger and smaller
        region = dst.crop(area).resize((max(1, round((area[2] - area[0]) * k * zoom / sx)),
                                        max(1, round((area[3] - area[1]) * k * zoom / sy))), Image.Resampling.LANCZOS)
        per_x, per_y = (area[2] - area[0]) / region.width, (area[3] - area[1]) / region.height  # dst px per region px
        for y in range(0, max(1, region.height - tmpl.height + 1)):
            for x in range(0, max(1, region.width - tmpl.width + 1), 2):
                score = _ncc(ImageChops, ImageStat, region.crop((x, y, x + tmpl.width, y + tmpl.height)), tmpl, full, ts)
                if score > best[0]:
                    best = (score, area[0] + x * per_x - cx, area[1] + y * per_y - cy)
    return (round(best[0], 3), best[1], best[2])


PANEL_WORDS = {"NUTRITIONFACTS", "NUTRITION", "FACTS", "SERVING", "SERVINGS", "CALORIES"}


def nutrition_panel(marks):
    """A heading or two corroborating panel words. A serving suggestion alone tells us nothing."""
    return ("NUTRITIONFACTS" in marks or
            bool({"NUTRITION", "FACTS"} & marks and len(PANEL_WORDS & marks) >= 2))


def package_marks(web):
    """Optional second check of package panels. Only ambiguity can be inferred
    from these words. They cannot select a front or authorise a listing."""
    try:
        photo = newitem_render._upright(web)[0].convert("L")
        photo.thumbnail((1600, 1600))
        scale = 2 if max(photo.size) <= 1280 else 1
        deadline = time.monotonic() + 3

        def read(im):
            buf = io.BytesIO()
            im.save(buf, "PNG")
            remaining = deadline - time.monotonic()
            found = words(buf.getvalue(), scale=scale, timeout=remaining) if remaining > 0 else None
            if found is None:
                return None
            # A shelf shot can contain nutrition tables on nearby packages.
            # Text confined to the margins cannot veto the chosen subject.
            return [(word, box) for word, box in found if word not in PANEL_WORDS or (
                .2 <= (box[0] + box[2] / 2) / im.width <= .8 and .2 <= (box[1] + box[3] / 2) / im.height <= .8)]

        found = read(photo)
        marks = {word for word, _ in found or ()}
        # An angled sticker may put the product name next to Nutrition
        # Facts. Try to read sparse or partial evidence within the same
        # time limit, without rotating the original or the display image.
        if found is not None and not nutrition_panel(marks) and (len(found) < 6 or marks & PANEL_WORDS):
            Image, _, _ = _pil()
            tilt = 4 if marks & PANEL_WORDS else 18
            for angle in (-tilt, tilt):
                more = read(photo.rotate(angle, resample=Image.Resampling.BICUBIC, fillcolor=255, expand=True))
                if more is None:
                    break
                marks.update(word for word, _ in more if word in PANEL_WORDS)
                if nutrition_panel(marks):
                    break
    except (OSError, media.Refused, newitem_render.Refused, hs.PillowMissing):
        return set()
    return marks


def photo_words(original):
    """[(word, (left, top, width, height))] for the label words tesseract reads on Mike's photo itself (same rules as
    ``words``, read at up to 1600 px; boxes in the upright photo's own px), or None when it cannot be read."""
    try:
        photo = newitem_render._upright(original)[0].convert("RGB")
    except (media.Refused, newitem_render.Refused):
        return None
    full = photo.width
    photo.thumbnail((1600, 1600))  # a phone photo's full size only slows tesseract down
    buf = io.BytesIO()
    photo.save(buf, "JPEG", quality=92)
    found = words(buf.getvalue(), scale=1)
    if found is None:
        return None
    k = full / photo.width
    return [(w, tuple(round(v * k) for v in box)) for w, box in found]


def _known(word, known) -> bool:
    """Is ``word`` (read on the edited picture) one of the words read on Mike's photo, allowing for OCR slips?"""
    return any(word in k or k in word or difflib.SequenceMatcher(None, word, k).ratio() >= KNOWN_RATIO
               for k in known if len(k) >= 3)


def text_changed(scores, known=None) -> bool:
    """True when a word the edited label shows is not in Mike's photo at that spot (judgeable words only): it looks
    unlike that spot, or it only looks a little like it (under WORD_SURE) and is not among the words read on the photo
    (when the photo reads at all). A plausible but different word in the same place is the case the second rule
    catches. Require an owner check if none of the edit's words can be compared, or if even one is too small
    and the source reader found no words. A genuinely blank label has no edited words to check."""
    if scores and all(score is None for _word, score in scores):
        return True
    for word, s in scores:
        if s is None:
            if not known:
                return True
            continue
        if s < WORD_MIN:
            return True
        if known and s < WORD_SURE and len(word) >= 4 and not _known(word, known):
            return True
    return False


def _near(where, box) -> bool:
    """Does the edit word ``box`` (left, top, width, height) sit where this photo word occurrence maps to
    (``where``, same form, on the edited picture)? Centres within one word height up or down, and within half the
    word's width plus one height sideways."""
    (l1, t1, w1, h1), (l2, t2, w2, h2) = where, box
    return abs((t1 + h1 / 2) - (t2 + h2 / 2)) <= h1 and abs((l1 + w1 / 2) - (l2 + w2 / 2)) <= w1 / 2 + h1


def _same_spot(a, b) -> bool:
    """Do two word boxes (left, top, width, height) on the edited picture cover the same printed word? Centres within
    half the smaller height up or down and half the smaller width sideways."""
    (l1, t1, w1, h1), (l2, t2, w2, h2) = a, b
    return (abs((t1 + h1 / 2) - (t2 + h2 / 2)) <= min(h1, h2) / 2
            and abs((l1 + w1 / 2) - (l2 + w2 / 2)) <= min(w1, w2) / 2)


def _same_word(read, word) -> bool:
    """Is ``read`` (a spot read again) the photo word ``word``? Stricter than ``_known``: the whole word, at most one
    letter different for a word of five letters or more (an OCR slip), exactly for shorter ones; never a fragment."""
    if abs(len(read) - len(word)) > 1:
        return False
    row = list(range(len(word) + 1))
    for i, a in enumerate(read, 1):
        prev, row[0] = row[0], i
        for j, b in enumerate(word, 1):
            prev, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, prev + (a != b))
    return row[-1] <= (1 if len(word) >= 5 else 0)


def spot_words(framed, where):
    """[(word, (left, top, width, height))] tesseract reads on the edited picture around one photo word occurrence's
    mapped spot ``where`` (same form): the spot padded by one word height on every side, enlarged so the word is about
    SPOT_HEIGHT px high, read by ``words`` (same rules and confidence); boxes in the edited picture's own px. Small
    label print the whole-picture read misses is legible here. None when it cannot be read (``words`` gives None, or
    the spot is off the picture or has no size): never evidence that a word is kept."""
    Image, _, _ = _pil()
    left, top, width, height = where
    if not (width > 0 and height > 0):
        return None
    im = Image.open(io.BytesIO(framed)).convert("L")
    box = (max(0, math.floor(left - height)), max(0, math.floor(top - height)),
           min(im.width, math.ceil(left + width + height)), min(im.height, math.ceil(top + 2 * height)))
    if box[2] - box[0] < 2 or box[3] - box[1] < 2:
        return None
    buf = io.BytesIO()
    im.crop(box).save(buf, "PNG")
    found = words(buf.getvalue(), scale=max(2, min(8, math.ceil(SPOT_HEIGHT / height))))
    if found is None:
        return None
    return [(w, (l + box[0], t + box[1], wd, ht)) for w, (l, t, wd, ht) in found]


def text_removed(kept, edit_found, reread=None) -> bool:
    """True when a word occurrence Mike's photo shows is gone from the edit. Each occurrence is checked at its own
    spot (``kept``: (word, score, where) from ``kept_scores``; ``edit_found``: [(word, box)] read on the edit).
    A spot that is clearly blank (under WORD_MIN; flat paper there scores -1) is gone, whatever else the edit reads:
    the same word elsewhere on the label never vouches for it. Otherwise a 4+ letter word that only looks a little
    like its spot (under WORD_SURE) or cannot be judged there is kept only if the edit reads the same word at that
    occurrence's place (each edit word vouches for one occurrence); when that is not established it counts as gone
    and the fallback is used (a word on the room behind the product costs only the polish).
    ``reread(where)`` ([(word, box)] or None, ``spot_words``): when the whole-edit read has no such word there, the
    spot is read again on its own, enlarged (small print the whole read misses); the same whole word read there
    (``_same_word``: one OCR slip at most, never a fragment), at
    ``where`` and not on print that already belongs to another occurrence (one that vouched for it, or one already
    kept by its likeness at its own spot), vouches for it. Spots are read
    again only after every whole-read twin is assigned; more than SPOT_READS unvouched words, a spot off the product
    or a failed read counts as gone."""
    unused = list(edit_found) if edit_found else []
    used = []  # edit boxes that already vouched for an occurrence
    pending = []  # occurrences the whole-edit read does not vouch for, in order
    accepted = []  # spots of occurrences already kept by likeness (or too short to judge): their print is not for hire
    for item in kept:
        word, s = item[0], item[1]
        where = item[2] if len(item) > 2 else None
        if len(word) < 3:
            continue
        if s is not None and s < WORD_MIN:
            return True
        if len(word) < 4 or (s is not None and s >= WORD_SURE):
            if where is not None:
                accepted.append(where)
            continue
        twin = next((i for i, (w, box) in enumerate(unused) if where is not None and _known(w, {word})
                     and _near(where, box)), None)
        if twin is None:
            pending.append((word, where))
        else:
            used.append(unused.pop(twin)[1])
    if not pending:
        return False
    if reread is None or len(pending) > SPOT_READS:
        return True
    for word, where in pending:  # only after every whole-read twin is spoken for: a reread never takes one
        if where is None:
            return True
        taken = used + accepted + [box for w, box in unused if _known(w, {word})]
        hit = next((box for w, box in reread(where) or [] if _same_word(w, word) and _near(where, box)
                    and not any(_same_spot(box, t) for t in taken)), None)
        if hit is None:
            return True
        used.append(hit)
    return False
