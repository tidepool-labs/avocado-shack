// node --test deploy/console-worker/worker.test.mjs   (hass/tests/test_console_worker.py runs it). No network: the console is a stand-in.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test, { mock } from "node:test";
import worker from "./worker.mjs";

const SITE = "https://theavocadoman.com", FORM = { "content-type": "application/x-www-form-urlencoded" };

async function ask(path, init = {}, answer = () => new Response("page", { headers: { "content-type": "text/html" } }), limits = {}) {
  const seen = [], free = { limit: async () => ({ success: true }) };
  const env = { SITE, PAGES: free, FORMS: free, ...limits, CONSOLE: { fetch: async (url, how) => { seen.push({ url, ...how }); return answer(); } } };
  const got = await worker.fetch(new Request(path.startsWith("http") ? path : SITE + path, { duplex: "half", ...init }), env);
  return { got, seen, text: await got.text() };
}

test("only our pages, by https and by the one name", async () => {
  for (const path of ["/admin", "/admin/", "/admin/sign-in", "/admin/link", "/admin/account", "/admin/?period=week", "/admin/item?key=A%20B"]) {
    const { got, seen } = await ask(path);
    assert.deepEqual([got.status, seen.length, seen[0].url], [200, 1, "http://theavocadoman.com" + path], path);
  }
  for (const path of ["/", "/administrator", "/admin.html", "/admin/../", "/Admin/", "/%61dmin/", "/admin/%2e%2e/x", "/admin//", "/admin/a/b", "/admin/a.php", "/admin/other", "/adminx", "/admin-x", "/admin/toString", "/admin/__proto__", "http://theavocadoman.com/admin/",
    "https://www.theavocadoman.com/admin/", "https://avocado-console.shop.workers.dev/admin/", "https://theavocadoman.com:8443/admin/", "https://theavocadoman.com.evil.example/admin/"]) {
    const { got, seen } = await ask(path);
    assert.deepEqual([got.status, seen.length, got.headers.get("cache-control")], [404, 0, "no-store"], path);
  }
  for (const method of ["PUT", "DELETE", "OPTIONS", "PATCH"]) {
    const { got, seen } = await ask("/admin/", { method });
    assert.deepEqual([got.status, seen.length], [405, 0], method);
  }
  for (const [method, path] of [["GET", "/admin/password"], ["HEAD", "/admin/sign-out"], ["POST", "/admin/"], ["POST", "/admin/account"], ["POST", "/admin/link"], ["POST", "/admin/inventory"]]) {
    const { got, seen } = await ask(path, { method, ...(method === "POST" ? { body: "t=a", headers: FORM } : {}) });
    assert.deepEqual([got.status, seen.length], [405, 0], method + path);
  }
  for (const [method, path] of [["GET", "/admin/sign-in?t=secret"], ["GET", "/admin/link?"], ["GET", "/admin/account?x"], ["POST", "/admin/sign-in?t=secret"], ["POST", "/admin/password?"]]) {
    const { got, seen } = await ask(path, { method, ...(method === "POST" ? { body: "t=a", headers: FORM } : {}) });
    assert.deepEqual([got.status, seen.length], [400, 0], method + path);
  }
});

test("only the headers the console reads are handed on, unchanged", async () => {
  const { seen } = await ask("/admin/sign-in", { method: "POST", body: "t=abc", headers: { ...FORM, cookie: "__Host-console=a; __Host-device=b", origin: "null", "sec-fetch-site": "cross-site",
    "cf-connecting-ip": "192.0.2.1", "x-forwarded-user": "mike", authorization: "Bearer x", referer: SITE + "/admin/" } });
  assert.deepEqual(Object.fromEntries(seen[0].headers), { ...FORM, cookie: "__Host-console=a; __Host-device=b", origin: "null", "sec-fetch-site": "cross-site" });
  assert.equal(new TextDecoder().decode(seen[0].body), "t=abc");
  assert.deepEqual([seen[0].method, seen[0].redirect, seen[0].cache], ["POST", "manual", "no-store"]);
  assert.equal((await ask("/admin/")).seen[0].headers.has("origin"), false);   // it doesn't make one up
});

test("what is no form of ours stops here", async () => {
  const twice = new Headers(FORM);
  twice.append("content-type", FORM["content-type"]);
  const pieces = (n) => new ReadableStream({ start(c) { for (let i = 0; i < n; i++) c.enqueue(new Uint8Array(1024)); c.close(); } });
  for (const [why, init] of Object.entries({
    "another type": { body: "{}", headers: { "content-type": "application/json" } }, "no type": { body: new Uint8Array(3) }, "two types": { body: "t=a", headers: twice },
    packed: { body: "t=a", headers: { ...FORM, "content-encoding": "gzip" } }, "too long": { body: "x".repeat(32 * 1024 + 1), headers: FORM },
    "too long, in pieces that say nothing": { body: pieces(33), headers: FORM },
    "more than it says": { body: pieces(1), headers: { ...FORM, "content-length": "10" } }, "less than it says": { body: pieces(1), headers: { ...FORM, "content-length": "2048" } },
    "two lengths": { body: pieces(1), headers: { ...FORM, "content-length": "1024, 1024" } }, "a length in another way": { body: pieces(1), headers: { ...FORM, "content-length": "+1024" } },
    "a length and pieces": { body: pieces(1), headers: { ...FORM, "content-length": "1024", "transfer-encoding": "chunked" } } })) {
    const { got, seen } = await ask("/admin/sign-in", { method: "POST", ...init });
    assert.deepEqual([got.status, seen.length], [400, 0], why);
  }
  assert.equal((await ask("/admin/sign-in", { method: "POST", body: pieces(32), headers: FORM })).seen[0].body.byteLength, 32 * 1024);
  assert.equal((await ask("/admin/sign-out", { method: "POST", headers: FORM })).seen[0].body.byteLength, 0);
  assert.equal((await ask("/admin/sign-out", { method: "POST", headers: { ...FORM, "content-length": "0" } })).seen.length, 1);
  assert.equal((await ask("/admin/sign-in", { method: "POST", body: pieces(1), headers: { ...FORM, "content-length": "1024" } })).seen.length, 1);
  assert.equal((await ask("/admin/sign-in", { method: "POST", body: pieces(1), headers: { ...FORM, "transfer-encoding": "chunked" } })).seen.length, 1);
  let ended = false;
  const endless = new ReadableStream({ pull(c) { c.enqueue(new Uint8Array(1024)); }, cancel() { ended = true; } });
  assert.deepEqual([(await ask("/admin/sign-in", { method: "POST", body: endless, headers: FORM })).got.status, ended], [400, true]);
});

test("each visitor has a limit, forms a smaller one, and nothing else is slowed", async () => {
  const counter = (most) => { const n = {}; return { n, limit: async ({ key }) => ({ success: (n[key] = (n[key] || 0) + 1) <= most }) }; };
  const limits = { PAGES: counter(5), FORMS: counter(2) };
  const form = (ip) => ask("/admin/password", { method: "POST", body: "name=a&password=b", headers: { ...FORM, "cf-connecting-ip": ip } }, undefined, limits);
  const page = (ip) => ask("/admin/sign-in", { headers: { "cf-connecting-ip": ip } }, undefined, limits);
  const all = [];
  for (const one of [form, form, form, page, page, page]) { const { got, seen } = await one("192.0.2.1"); all.push([got.status, seen.length]); }
  assert.deepEqual(all, [[200, 1], [200, 1], [429, 0], [200, 1], [200, 1], [429, 0]]);
  assert.equal((await form("192.0.2.2")).got.status, 200);   // the owner, somewhere else
  await ask("/administrator", { headers: { "cf-connecting-ip": "192.0.2.3" } }, undefined, limits);
  assert.equal(limits.PAGES.n["192.0.2.3"], undefined);
  const broken = { limit: async () => { throw new Error("no count"); } };
  assert.equal((await ask("/admin/", {}, undefined, { PAGES: broken })).got.status, 200);
});

test("the answer comes back as it is, each cookie by itself", async () => {
  const { got, seen } = await ask("/admin/sign-in", { method: "POST", body: "t=a", headers: FORM }, () => {
    const headers = new Headers({ location: "account", "content-security-policy": "default-src 'none'", "cache-control": "no-store, private, max-age=0" });
    headers.append("set-cookie", "__Host-console=a; Path=/; Secure");
    headers.append("set-cookie", "__Host-device=b; Path=/; Secure");
    return new Response(null, { status: 303, headers });
  });
  assert.deepEqual([got.status, got.headers.get("location"), got.headers.get("content-security-policy"), seen.length], [303, "account", "default-src 'none'", 1]);
  assert.deepEqual(got.headers.getSetCookie(), ["__Host-console=a; Path=/; Secure", "__Host-device=b; Path=/; Secure"]);
  assert.equal((await ask("/admin/", {}, () => new Response("x", { headers: { "cache-control": "public, max-age=600" } }))).got.headers.get("cache-control"), "no-store, private, max-age=0");
});

test("when the console doesn't answer: once, a plain page, no reason", async () => {
  const { got, seen, text } = await ask("/admin/sign-in", { method: "POST", body: "t=a", headers: FORM }, () => { throw new Error("canary 127.0.0.1"); });
  assert.deepEqual([got.status, seen.length, got.headers.get("cache-control"), text.includes("canary")], [503, 1, "no-store", false]);
});

test("one clock for all of it: counting, a slow form, a slow console, an answer that stops or breaks off", async () => {
  const quick = mock.method(AbortSignal, "timeout", () => { const c = new AbortController(); setTimeout(() => c.abort(), 30); return c.signal; });
  try {
    let ended = false;
    const drip = new ReadableStream({ start(c) { c.enqueue(new Uint8Array(10)); }, cancel() { ended = true; } });   // begins and never ends
    const slow = await ask("/admin/sign-in", { method: "POST", body: drip, headers: FORM });
    assert.deepEqual([slow.got.status, slow.seen.length, ended], [400, 0, true]);
    const seen = [], free = { limit: async () => ({ success: true }) };
    const hangs = { fetch: (url, how) => { seen.push(url); return new Promise((_, no) => how.signal?.addEventListener("abort", () => no(new Error("late")))); } };   // without a clock: for ever
    const got = await worker.fetch(new Request(SITE + "/admin/"), { SITE, PAGES: free, FORMS: free, CONSOLE: hangs });
    assert.deepEqual([got.status, seen.length], [503, 1]);
    const never = { limit: () => new Promise(() => {}) }, post = { method: "POST", body: "t=a", headers: FORM };
    for (const [why, path, init, limits] of [["PAGES", "/admin/", {}, { PAGES: never }], ["PAGES", "/admin/sign-in", post, { PAGES: never }], ["FORMS", "/admin/sign-in", post, { FORMS: never }]]) {
      const { got, seen } = await ask(path, init, undefined, limits);   // nobody counts and nobody says so
      assert.deepEqual([got.status, seen.length], [503, 0], why + path);
    }
    const deaf = await ask("/admin/", {}, () => new Promise(() => {}));   // doesn't listen to the clock
    assert.deepEqual([deaf.got.status, deaf.seen.length], [503, 1]);
    const stops = await ask("/admin/", {}, () => new Response(new ReadableStream({ start(c) { c.enqueue(new TextEncoder().encode("private half")); } })));
    assert.deepEqual([stops.got.status, stops.text.includes("private")], [503, false]);
  } finally { quick.mock.restore(); }
  const half = () => new Response(new ReadableStream({ start(c) { c.enqueue(new TextEncoder().encode("private half")); }, pull(c) { c.error(new Error("gone")); } }));
  const { got, text } = await ask("/admin/", {}, half);
  assert.deepEqual([got.status, text.includes("private")], [503, false]);
});

test("a visitor is sent on only to the console's own pages", async () => {
  const to = (location) => ask("/admin/sign-in", { method: "POST", body: "t=a", headers: FORM }, () => new Response(null, { status: 303, headers: { location } }));
  for (const where of ["account", "code", "sign-in", "./", "/admin/"]) assert.equal((await to(where)).got.status, 303, where);
  for (const where of ["https://evil.example/", "//evil.example", "/", "../", "account?x"]) {
    const { got } = await to(where);
    assert.deepEqual([got.status, got.headers.get("location")], [503, null], where);
  }
  const bare = (location) => ask("/admin", {}, () => new Response(null, { status: 308, headers: { location } }));   // there the short ones lead out of the console
  assert.equal((await bare("/admin/")).got.headers.get("location"), "/admin/");
  for (const where of ["./", "account", "code", "sign-in"]) assert.equal((await bare(where)).got.status, 503, where);
});

test("the settings shut the other doors, and nothing is logged", () => {
  const raw = readFileSync(new URL("./wrangler.jsonc", import.meta.url), "utf8");
  const set = JSON.parse(raw.replace(/^\s*\/\/.*$/gm, ""));
  assert.deepEqual([set.workers_dev, set.preview_urls, set.observability.enabled, set.vars.SITE], [false, false, false, SITE]);
  assert.deepEqual(set.ratelimits.map((r) => [r.name, r.simple.limit, r.simple.period]), [["PAGES", 120, 60], ["FORMS", 15, 60]]);
  assert.ok(!("routes" in set) && !("route" in set) && !("env" in set));   // to deploy opens no way in
  assert.ok(raw.includes(`${SITE}/admin and ${SITE}/admin/* (`));   // the two that Graham adds
  assert.doesNotMatch(readFileSync(new URL("./worker.mjs", import.meta.url), "utf8"), /console\.(log|error|warn|info)|waitUntil|caches\./);
});
