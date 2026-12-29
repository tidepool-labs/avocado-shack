"""HASS-CLOUD-CODEX-1: the Hermes side of Hass's cloud reads, run by the HERMES Python (hass/cloud_codex.py), never imported
by Hass. argv: HERMES_ROOT; stdin: {"model", "effort", "instructions", "text", "images", "timeout"} and (AGE-1713) an optional
"profile"; stdout: one line {"ok": true, "text", "model", "ms"} or {"ok": false, "code", "ms"}. No prompt, body, path, header,
credential or error text is printed. Without "profile" the call is OpenAI Responses through the Codex sign-in; with "profile"
it is one Anthropic Messages call through that Hermes profile's own Anthropic credential (HERMES_HOME = the profile), no
extended thinking (effort is not sent), stopped at the request's timeout."""
import json, os, re, sys, threading, time  # noqa: E401
from pathlib import Path
KEYS, EFFORTS = {"model", "effort", "instructions", "text", "images", "timeout"}, ("low", "medium")
PROFILE, MAX_TOKENS = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}"), 2048
class _Code(Exception): pass  # noqa: E701,E302
def _request(raw):  # noqa: E302
    try: req = json.loads(raw)
    except ValueError: raise _Code("usage") from None
    ok = (isinstance(req, dict) and KEYS <= set(req) <= KEYS | {"profile"} and isinstance(req["model"], str) and 0 < len(req["model"]) <= 100
          and req["effort"] in EFFORTS and isinstance(req["instructions"], str) and req["instructions"].strip()
          and isinstance(req["text"], str) and isinstance(req["images"], list) and (req["text"] or req["images"])
          and all(isinstance(i, str) and i.startswith("data:image/") for i in req["images"])
          and type(req["timeout"]) is int and 5 <= req["timeout"] <= (40 if req["images"] else 20) and ("profile" not in req or profile_ok(req["profile"])))
    if not ok: raise _Code("usage")
    return req

def profile_ok(name) -> bool:
    return isinstance(name, str) and PROFILE.fullmatch(name) is not None

def _profile(raw):
    """The request's valid "profile" name, else None (a bad one is refused as ``usage`` by _request on the codex path)."""
    try: req = json.loads(raw)
    except ValueError: return None
    return req["profile"] if isinstance(req, dict) and profile_ok(req.get("profile")) else None

def run(raw, resolve, post, clock=time.monotonic) -> dict:
    """One call. ``resolve() -> (token or None, base_url)`` (Hermes' one resolution); ``post(url, headers, payload, timeout)
    -> (status, text lines)`` (SSE lines, or the error body); a raised TimeoutError is ``timeout``, any other error ``api``."""
    started = clock()
    try:
        req = _request(raw)
        try: token, base = resolve()
        except Exception: raise _Code("hermes") from None  # noqa: BLE001 - its text could name a path
        if not token: raise _Code("auth")
        content = [{"type": "input_text", "text": req["text"]}] * bool(req["text"]) + [{"type": "input_image", "image_url": u} for u in req["images"]]
        payload = {"model": req["model"], "store": False, "stream": True, "instructions": req["instructions"],
                   "reasoning": {"effort": req["effort"]}, "input": [{"type": "message", "role": "user", "content": content}]}
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json", "Accept": "text/event-stream"}
        text = _stream(post, base.strip().rstrip("/") + "/responses", headers, payload, req["timeout"], lambda: clock() - started)
        return {"ok": True, "text": text, "model": req["model"], "ms": round((clock() - started) * 1000)}
    except _Code as code:
        return {"ok": False, "code": code.args[0], "ms": round((clock() - started) * 1000)}

def run_claude(raw, chat, clock=time.monotonic) -> dict:
    """AGE-1713: one Anthropic call. ``chat(model, messages, timeout) -> text`` (the profile's Hermes client); a raised
    TimeoutError is ``timeout``, an HTTP status 401/403 ``auth``, 429 ``rate``, 404 ``model``, anything else ``api``."""
    started = clock()
    try:
        req = _request(raw)
        content = [{"type": "text", "text": req["text"]}] * bool(req["text"]) + [{"type": "image_url", "image_url": {"url": u}} for u in req["images"]]
        messages = [{"role": "system", "content": req["instructions"]}, {"role": "user", "content": content}]
        try: text = chat(req["model"], messages, req["timeout"])
        except _Code: raise
        except TimeoutError: raise _Code("timeout") from None
        except Exception as exc:  # noqa: BLE001 - only its status code is kept, never its text
            status = getattr(exc, "status_code", None)
            raise _Code("auth" if status in (401, 403) else "rate" if status == 429 else "model" if status == 404
                        else "timeout" if "timeout" in type(exc).__name__.lower() else "api") from None
        if not isinstance(text, str) or not text.strip(): raise _Code("api")
        return {"ok": True, "text": text, "model": req["model"], "ms": round((clock() - started) * 1000)}
    except _Code as code:
        return {"ok": False, "code": code.args[0], "ms": round((clock() - started) * 1000)}

def _stream(post, url, headers, payload, timeout, spent) -> str:
    parts, done = [], False
    try:
        status, lines = post(url, headers, payload, timeout)
        if status in (401, 403) or status == 429: raise _Code("rate" if status == 429 else "auth")
        if status != 200: raise _Code("model" if status in (400, 404) and "model_not_found" in "".join(lines) else "api")
        for line in lines:
            if spent() > timeout: raise TimeoutError
            if not line.startswith("data:") or line[5:].strip() in ("", "[DONE]"): continue
            event = json.loads(line[5:])
            kind = event.get("type") if isinstance(event, dict) else None
            if kind == "response.output_text.delta" and isinstance(event.get("delta"), str): parts.append(event["delta"])
            done = done or kind == "response.completed"
            if kind in ("response.failed", "response.incomplete", "error"): raise _Code("api")
    except _Code: raise
    except TimeoutError: raise _Code("timeout") from None
    except Exception: raise _Code("api") from None  # noqa: BLE001 - a broken stream is a failed call; its text is never kept
    if not done or not parts: raise _Code("api")
    return "".join(parts)

def _boot(root):
    sys.path[0:1] = [root]  # this script's folder (hass/) never shadows a Hermes module
    os.chdir(root)
    sys._hermes_pin_default_home = True  # type: ignore[attr-defined]
    import hermes_bootstrap  # noqa: F401  (the dependency bootstrap the hermes launcher runs)

def _hermes(root):
    """(resolve, post) of the Hermes install at ``root``: its bootstrap, its credential resolution, its httpx."""
    _boot(root)
    import httpx
    from agent.auxiliary_client import _resolve_codex_credential_and_base
    def post(url, headers, payload, timeout):  # noqa: E306
        try:
            with httpx.Client(timeout=httpx.Timeout(timeout, connect=5)) as http, http.stream("POST", url, headers=headers, json=payload) as resp:
                return resp.status_code, list(resp.iter_lines())
        except httpx.TimeoutException: raise TimeoutError from None
    return _resolve_codex_credential_and_base, post

def _claude(root, profile):
    """AGE-1713: ``chat`` for run_claude: Hermes' own Anthropic client resolved with HERMES_HOME = ~/.hermes/profiles/<profile>
    (that profile's credential; Hass never sees it). One call, no provider fallback; stopped at ``timeout``."""
    home = Path.home() / ".hermes" / "profiles" / profile
    if not home.is_dir(): raise FileNotFoundError("profile")
    os.environ["HERMES_HOME"] = str(home)
    _boot(root)
    from agent.auxiliary_client import resolve_provider_client
    def chat(model, messages, timeout):  # noqa: E306
        client, final = resolve_provider_client("anthropic", model=model)
        if client is None: raise _Code("auth")
        return _bounded(lambda: client.chat.completions.create(model=final, messages=messages, max_tokens=MAX_TOKENS).choices[0].message.content, timeout)
    return chat

def _bounded(call, timeout):
    """``call()``'s result or its exception, or TimeoutError once ``timeout`` s pass (the call is left on a daemon thread)."""
    box, done = [], threading.Event()
    def run_it():  # noqa: E306
        try: box.append((True, call()))
        except BaseException as exc: box.append((False, exc))  # noqa: BLE001 - mapped to a code by run_claude
        finally: done.set()
    threading.Thread(target=run_it, daemon=True).start()
    if not done.wait(timeout): raise TimeoutError
    if not box[0][0]: raise box[0][1]
    return box[0][1]

def main(argv, stdin=sys.stdin, stdout=sys.stdout, hermes=_hermes, claude=_claude) -> int:
    raw, call = stdin.read(16 * 1024 * 1024), None
    profile = _profile(raw)
    try: call = (claude(argv[1], profile) if profile else hermes(argv[1])) if len(argv) == 2 else None
    except Exception: call = False  # noqa: BLE001 - no traceback: it could carry paths
    if not call: out = {"ok": False, "code": "usage" if call is None else "hermes", "ms": 0}
    else: out = run_claude(raw, call) if profile else run(raw, *call)
    print(json.dumps(out, sort_keys=True), file=stdout, flush=True)
    return 0 if out["ok"] else 1

if __name__ == "__main__":
    sys.exit(main(sys.argv))
