// The way from theavocadoman.com/admin to the owners' console (AGE-8149; docs/hass/OWNER-DASHBOARD.md). Built, not deployed: only Graham does that.
// It decides nothing about who may look; hass/console_server.py does. It lets through only what that server can use, once, and gives the answer back
// as it is. It keeps nothing, logs nothing and has no key. CONSOLE is a VPC service: its own settings say where it connects, not the address asked for here.

const FORM = "application/x-www-form-urlencoded", MOST = 32 * 1024, SECONDS = 25;
const HANDED_ON = ["cookie", "origin", "sec-fetch-site"];   // all the console reads. Nothing about who or where the visitor is
// The console's pages, as signin.PAGES and views.ROUTES have them (hass/tests/test_console_worker.py compares). What is not here never reaches our machine.
// Cloudflare tidies an address before it gets here (/%61dmin/ comes as /admin/), so this is about the tidied one. /admin?x is not on our two routes: the shop answers it.
const NUMBERS = ["/", "/inventory", "/sells", "/item"];   // the only ones that take a query
const LOOK = ["", ...NUMBERS, "/sign-in", "/link", "/code", "/account"];
const SEND = ["/sign-in", "/passkey", "/password", "/code", "/new-passkey", "/remove-passkey", "/new-password", "/sign-out"];
const GO = ["./", "sign-in", "code", "account", "/admin/"];   // where the console sends a visitor on to
const PLAIN = { "content-type": "text/plain; charset=utf-8", "cache-control": "no-store", "x-content-type-options": "nosniff", "x-robots-tag": "noindex, nofollow" };

const say = (status, words) => new Response(words + "\n", { status, headers: PLAIN });

async function form(request, soon) {
  // The form as bytes, or null when it is none of ours. Doubled headers arrive here as "a, b", so they are not equal to what is wanted.
  // Exactly this type and nothing behind it: that is what a browser sends for the forms on our pages.
  if ((request.headers.get("content-type") || "").toLowerCase() !== FORM || request.headers.has("content-encoding")) return null;
  const parts = [];
  let size = 0;
  const reader = request.body && request.body.getReader();
  let all = !reader;
  try {
    while (!all) {   // counted, not believed: a length can be missing or wrong
      const { done, value } = await soon(reader.read());
      if (done) { all = true; break; }
      size += value.byteLength;
      if (size > MOST) return null;
      parts.push(value);
    }
  } finally {
    if (!all) reader.cancel().catch(() => {});   // too long, or his time is up: nobody goes on taking it in
  }
  const told = request.headers.get("content-length");   // what of the original framing can still be seen here
  if (told !== null && (told !== String(size) || request.headers.has("transfer-encoding"))) return null;   // both together: two ways to say where it ends
  const whole = new Uint8Array(size);
  let at = 0;
  for (const part of parts) { whole.set(part, at); at += part.byteLength; }
  return whole;
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const page = url.pathname.startsWith("/admin") ? url.pathname.slice(6) : null, sends = request.method === "POST";
    if (url.origin !== env.SITE || ![...LOOK, ...SEND].includes(page)) return say(404, "Not found.");
    if (!(sends ? SEND : ["GET", "HEAD"].includes(request.method) ? LOOK : []).includes(page)) return say(405, "Not allowed.");
    if (request.url.includes("?") && (sends || !NUMBERS.includes(page))) return say(400, "That didn't work.");
    // For everything we wait for: the counting, his form coming in, the console, its answer. It ends our waiting, no more: a form that is
    // already on its way to the console can still be done there after he was told that it can't be reached.
    const clock = AbortSignal.timeout(SECONDS * 1000);
    const late = new Promise((_, no) => clock.addEventListener("abort", () => no(new Error("late")), { once: true }));
    late.catch(() => {});
    const soon = (wait) => Promise.race([wait, late]);   // also ends a wait that doesn't listen to the clock itself
    try {
      // Each visitor for himself, by the address Cloudflare saw. It is used for this count only: not handed on, not kept.
      // The counting is Cloudflare's and only about right; the console has a limit of its own. When it can't count, he may go on.
      const who = request.headers.get("cf-connecting-ip") || "";
      for (const limit of sends ? [env.PAGES, env.FORMS] : [env.PAGES]) {
        const { success } = await soon(limit.limit({ key: who }).catch(() => ({ success: true })));
        if (!success) return say(429, "That was a lot at once. Please wait a minute.");
      }
      const headers = new Headers();
      for (const name of HANDED_ON) if (request.headers.has(name)) headers.set(name, request.headers.get(name));
      let body;
      if (sends) {
        body = await form(request, soon).catch(() => null);
        if (body === null) return say(400, "That didn't work.");
        headers.set("content-type", FORM);
      }
      // Once: a form must not arrive twice. http is only the last step, inside our own machine; the way there is the tunnel.
      const got = await soon(env.CONSOLE.fetch(env.SITE.replace("https:", "http:") + url.pathname + url.search,
        { method: request.method, headers, body, redirect: "manual", cache: "no-store", signal: clock }));
      const whole = await soon(got.arrayBuffer());   // first all of it: an answer that breaks off becomes the plain page below, not half a page
      const where = got.headers.get("location");   // also by where it leads from here: from /admin, without the slash, "./" is the shop's front page
      if (where !== null && !(GO.includes(where) && new URL(where, url).pathname.startsWith("/admin/"))) throw new Error("not one of ours");
      const back = new Headers(got.headers);   // each Set-Cookie stays a header of its own
      back.set("cache-control", "no-store, private, max-age=0");
      return new Response(request.method === "HEAD" ? null : whole, { status: got.status, headers: back });
    } catch {
      return say(503, "The console can't be reached right now. Please try again in a few minutes.");
    }
  },
};
