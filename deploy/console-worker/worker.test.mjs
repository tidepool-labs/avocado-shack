// node --test deploy/console-worker/worker.test.mjs   (hass/tests/test_console_worker.py runs it). No network: the console is a stand-in.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import worker from "./worker.mjs";

const SITE = "https://theavocadoman.com", FORM = { "content-type": "application/x-www-form-urlencoded" };

async function ask(path, init = {}, answer = () => new Response("page", { headers: { "content-type": "text/html" } })) {
  const seen = [];
  const env = { SITE, CONSOLE: { fetch: async (url, how) => { seen.push({ url, ...how }); return answer(); } } };
  const got = await worker.fetch(new Request(path.startsWith("http") ? path : SITE + path, { duplex: "half", ...init }), env);
  return { got, seen, text: await got.text() };
}

test("only our pages, by https and by the one name", async () => {
  for (const path of ["/admin", "/admin/", "/admin/sign-in", "/admin/new-passkey", "/admin/item?key=A%20B"]) {
    const { got, seen } = await ask(path);
    assert.deepEqual([got.status, seen.length, seen[0].url], [200, 1, "http://theavocadoman.com" + path], path);
  }
  for (const path of ["/", "/administrator", "/admin.html", "/admin/../", "/Admin/", "/%61dmin/", "/admin/%2e%2e/x", "/admin//", "/admin/a/b", "/admin/a.php", "http://theavocadoman.com/admin/",
    "https://www.theavocadoman.com/admin/", "https://avocado-console.shop.workers.dev/admin/", "https://theavocadoman.com:8443/admin/", "https://theavocadoman.com.evil.example/admin/"]) {
    const { got, seen } = await ask(path);
    assert.deepEqual([got.status, seen.length, got.headers.get("cache-control")], [404, 0, "no-store"], path);
  }
  for (const method of ["PUT", "DELETE", "OPTIONS", "PATCH"]) {
    const { got, seen } = await ask("/admin/", { method });
    assert.deepEqual([got.status, seen.length], [405, 0], method);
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
    "too long, in pieces that say nothing": { body: pieces(33), headers: FORM } })) {
    const { got, seen } = await ask("/admin/sign-in", { method: "POST", ...init });
    assert.deepEqual([got.status, seen.length], [400, 0], why);
  }
  assert.equal((await ask("/admin/sign-in", { method: "POST", body: pieces(32), headers: FORM })).seen[0].body.byteLength, 32 * 1024);
  assert.equal((await ask("/admin/sign-out", { method: "POST", headers: FORM })).seen[0].body.byteLength, 0);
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

test("the settings shut the other doors, and nothing is logged", () => {
  const raw = readFileSync(new URL("./wrangler.jsonc", import.meta.url), "utf8");
  const set = JSON.parse(raw.replace(/^\s*\/\/.*$/gm, ""));
  assert.deepEqual([set.workers_dev, set.preview_urls, set.observability.enabled, set.vars.SITE], [false, false, false, SITE]);
  assert.deepEqual(set.routes.map((r) => r.pattern), [SITE + "/admin", SITE + "/admin/*"]);
  assert.doesNotMatch(readFileSync(new URL("./worker.mjs", import.meta.url), "utf8"), /console\.(log|error|warn|info)|waitUntil|caches\./);
});
