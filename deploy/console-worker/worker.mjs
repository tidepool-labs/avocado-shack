// The way from theavocadoman.com/admin to the owners' console (AGE-8149; docs/hass/OWNER-DASHBOARD.md). Built, not deployed: only Graham does that.
// It decides nothing about who may look; hass/console_server.py does. It lets through only what that server can use, once, and gives the answer back
// as it is. It keeps nothing, logs nothing and has no key. CONSOLE is a VPC service: its own settings say where it connects, not the address asked for here.

const FORM = "application/x-www-form-urlencoded", MOST = 32 * 1024, SECONDS = 25;
const HANDED_ON = ["cookie", "origin", "sec-fetch-site"];   // all the console reads. Nothing about who or where the visitor is
const PATH = /^\/admin(\/[a-z-]*)?$/;
const PLAIN = { "content-type": "text/plain; charset=utf-8", "cache-control": "no-store", "x-content-type-options": "nosniff", "x-robots-tag": "noindex, nofollow" };

const say = (status, words) => new Response(words + "\n", { status, headers: PLAIN });

async function form(request) {
  // The form as bytes, or null when it is none of ours. Doubled headers arrive here as "a, b", so they are not equal to what is wanted.
  if ((request.headers.get("content-type") || "").toLowerCase() !== FORM || request.headers.has("content-encoding")) return null;
  const parts = [];
  let size = 0;
  for await (const part of request.body || []) {   // counted, not believed: a length can be missing or wrong
    size += part.byteLength;
    if (size > MOST) return null;
    parts.push(part);
  }
  const whole = new Uint8Array(size);
  let at = 0;
  for (const part of parts) { whole.set(part, at); at += part.byteLength; }
  return whole;
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.origin !== env.SITE || !PATH.test(url.pathname)) return say(404, "Not found.");
    if (!["GET", "HEAD", "POST"].includes(request.method)) return say(405, "Not allowed.");
    const headers = new Headers();
    for (const name of HANDED_ON) if (request.headers.has(name)) headers.set(name, request.headers.get(name));
    let body;
    if (request.method === "POST") {
      body = await form(request).catch(() => null);
      if (body === null) return say(400, "That didn't work.");
      headers.set("content-type", FORM);
    }
    try {
      // Once: a form must not arrive twice. http is only the last step, inside our own machine; the way there is the tunnel.
      const got = await env.CONSOLE.fetch(env.SITE.replace("https:", "http:") + url.pathname + url.search,
        { method: request.method, headers, body, redirect: "manual", cache: "no-store", signal: AbortSignal.timeout(SECONDS * 1000) });
      const back = new Headers(got.headers);   // each Set-Cookie stays a header of its own
      back.set("cache-control", "no-store, private, max-age=0");
      return new Response(got.body, { status: got.status, headers: back });
    } catch {
      return say(503, "The console can't be reached right now. Please try again in a few minutes.");
    }
  },
};
