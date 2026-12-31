// node --test deploy/club-worker/worker.test.mjs   (hass/tests/test_club_worker.py runs it). No network, no real address: the store is SQLite, the mail service a stand-in.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { DatabaseSync } from "node:sqlite";
import test, { afterEach, mock } from "node:test";
import worker from "./worker.mjs";

const HOME = "https://club.avoshack.com", WWW = "https://www.avoshack.com", KEY = "k".repeat(40), DAY = 86400e3;
const HIKE = { id: "bluff", title: "Bluff Trail", status: "scheduled", rsvpEnabled: true, capacity: 4, meetingPoint: "The Shack", startsAt: "2099-05-02T09:00:00-07:00" };

// What the Worker uses of D1, on SQLite. A batch is one transaction, as there.
function d1() {
  const db = new DatabaseSync(":memory:");
  const go = (sql, args) => (/^SELECT|RETURNING/.test(sql) ? { results: db.prepare(sql).all(...args) } : { meta: { changes: Number(db.prepare(sql).run(...args).changes) } });
  const wrap = (sql, args = []) => ({ go: () => go(sql, args), bind: (...a) => wrap(sql, a), run: async () => go(sql, args), first: async () => db.prepare(sql).get(...args) ?? null, all: async () => go(sql, args) });
  return { db, prepare: (sql) => wrap(sql), batch: async (all) => { if (!all.length) throw new Error("D1_ERROR: No SQL statements detected."); db.exec("BEGIN"); try { const got = all.map((one) => one.go()); db.exec("COMMIT"); return got; } catch (e) { db.exec("ROLLBACK"); throw e; } } };
}

function shop({ hikes = [HIKE], signup = "open", ...more } = {}) {
  const inbox = [], sink = [], issues = [], keys = new Map(), here = { hikes, mailWorks: true };
  const env = { HOME, SHOPS: [WWW, "https://theavocadoman.com"], HIKES: WWW + "/community.json", RESEND_KEY: "test", HASS_KEY: KEY, DB: d1(), FORMS: { limit: async () => ({ success: true }) }, ...more };
  env.DB.db.exec("CREATE TABLE club_settings (id INTEGER PRIMARY KEY, signup TEXT NOT NULL)");
  const setMode = (mode) => env.DB.db.prepare("INSERT INTO club_settings VALUES (1, ?) ON CONFLICT DO UPDATE SET signup = excluded.signup").run(mode);
  if (signup !== null) setMode(signup);
  mock.method(globalThis, "fetch", async (url, how) => {
    if (url === env.HIKES) return Response.json({ clubName: "Club", events: here.hikes, routeIdeas: [] }, { status: here.hikes ? 200 : 500 });
    if (here.marketing && !["https://api.resend.com/emails", "https://api.resend.com/emails/batch"].includes(url)) return here.marketing(url, how);
    if (url === "https://api.resend.com/emails/batch") {   // as Resend's pages say: one key, one sending, and the same key with other words is refused
      const key = how.headers["idempotency-key"], all = JSON.parse(how.body);
      here.tries = (here.tries || 0) + 1;
      const mode = Array.isArray(here.batch) ? here.batch.shift() : here.batch;   // a list: one for each try
      if (typeof mode === "function") await mode();   // something else happens while the batch is on its way
      if (mode === "refuses") return Response.json({ name: "daily_quota_exceeded" }, { status: 429 });
      if (mode === "is down") return new Response("<html>", { status: 503 });
      if (keys.has(key) && keys.get(key) !== how.body) return Response.json({ name: "invalid_idempotent_request" }, { status: 409 });
      if (!keys.has(key)) { keys.set(key, how.body); issues.push(...all); }
      if (mode === "slowly") await new Promise((ok) => setTimeout(ok, 20));
      if (mode === "answer lost") throw new Error("timeout");
      return Response.json({ data: all.map((_, i) => ({ id: "b" + i })) });
    }
    assert.equal(url, "https://api.resend.com/emails");
    if (here.mailWorks === "never answers") throw new Error("timeout");
    if (!here.mailWorks) return Response.json({ name: "daily_quota_exceeded" }, { status: 429 });
    const one = JSON.parse(how.body);
    (one.to[0] === "delivered@resend.dev" ? sink : inbox).push(one);
    return Response.json({ id: "m" });
  });
  const ask = async (path, init) => { const got = await worker.fetch(new Request(path.startsWith("https:") ? path : HOME + path, init), env); return { status: got.status, headers: got.headers, text: await got.text() }; };
  const post = async (path, data, headers = {}) => { const got = await ask("/api/" + path, { method: "POST", headers: { origin: WWW, "content-type": "application/json", ...headers }, body: typeof data === "string" ? data : JSON.stringify(data) }); return { ...got, ...JSON.parse(got.text) }; };
  const link = (n = -1) => /https:\/\/\S+\/(you|place)\?\S+/.exec(inbox.at(n).text)[0];
  const press = async (url, words) => { const form = [...(await ask(url)).text.matchAll(/action="([^"]+)"><button[^>]*>([^<]+)/g)].find((b) => b[2].includes(words)); assert.ok(form, words); return ask(form[1].replace("&amp;", "&"), { method: "POST" }); };
  return { env, here, inbox, sink, issues, ask, post, link, press, setMode, rows: (table) => env.DB.db.prepare(`SELECT * FROM ${table}`).all().map((r) => ({ ...r })) };
}
afterEach(() => mock.restoreAll());
const at = async (days, what) => { mock.timers.enable({ apis: ["Date"], now: Date.now() + days * DAY }); try { return await what(); } finally { mock.timers.reset(); } };
const on = (s) => s.rows("readers").map((r) => [r.email, r.newsletter, r.hikes]);

test("news: nobody is on a list before the button behind the link in his mail, each choice is its own, one press leaves", async () => {
  const s = shop(), first = await s.post("subscriptions", { email: " Ann@Example.com ", newsletter: true });
  assert.deepEqual([first.status, first.saved, s.inbox.length, s.inbox[0].to], [200, true, 1, ["ann@example.com"]]);
  assert.deepEqual(on(s), [["ann@example.com", 0, 0]]);
  assert.match((await s.ask(s.link())).text, /Avocado Shack<\/strong>, Morro Bay.*You asked for:.*Michael.*Yes, send it to me.*Do nothing, and we send you nothing/s);
  await s.ask(s.link());   // a mail program that opens links agrees to nothing
  assert.deepEqual(on(s), [["ann@example.com", 0, 0]]);
  assert.match((await s.press(s.link(), "Yes")).text, /You’re on the list\./);
  assert.deepEqual(on(s), [["ann@example.com", 1, 0]]);
  await s.post("subscriptions", { email: "ann@example.com", hikes: true });
  assert.deepEqual(on(s), [["ann@example.com", 1, 0]]);
  await s.press(s.link(), "Yes");
  assert.deepEqual(on(s), [["ann@example.com", 1, 1]]);
  assert.match((await s.press(s.link(), "Leave the hiking")).text, /You’re on the list/);
  assert.deepEqual(on(s), [["ann@example.com", 1, 0]]);
  assert.match((await s.press(s.link(), "Leave, and delete")).text, /You’re not on our list/);
  assert.deepEqual(s.rows("readers"), []);
  assert.match((await s.ask(s.link())).text, /You’re not on our list/);
});

test("news: the button confirms what its page showed, not what a stranger asked for since", async () => {
  const s = shop();
  await s.post("subscriptions", { email: "ann@example.com", newsletter: true });
  const shown = /action="([^"]+join[^"]+)"/.exec((await s.ask(s.link())).text)[1].replace("&amp;", "&");
  await s.post("subscriptions", { email: "ann@example.com", hikes: true });
  assert.match((await s.ask(shown, { method: "POST" })).text, /One press/);
  assert.deepEqual(on(s), [["ann@example.com", 1, 0]]);
});

test("the page tells a stranger nothing about who is on a list or on a hike", async () => {
  const s = shop();
  const news = [await s.post("subscriptions", { email: "ann@example.com", newsletter: true })];
  await s.press(s.link(), "Yes");
  news.push(await s.post("subscriptions", { email: "ann@example.com", newsletter: true }));
  assert.equal(news[0].text, news[1].text);
  assert.match(s.inbox.at(-1).subject, /already/);
  const go = (partySize) => s.post("rsvps", { eventId: "bluff", email: "bob@example.com", name: "Bob", partySize });
  const places = [await go(3), await go(1)];
  assert.equal(places[0].text, places[1].text);
  assert.match(s.inbox.at(-1).text, /for 3 people/);
  assert.equal(s.rows("places").length, 1);
  // One place left: a group of two doesn't fit, whoever asks, and he who has a place keeps it.
  const eve = await s.post("rsvps", { eventId: "bluff", email: "eve@example.com", name: "Eve", partySize: 2 }), bob = await go(2);
  assert.deepEqual([eve.status, eve.text, s.inbox.length], [409, bob.text, 4]);
  assert.deepEqual(s.rows("places").map((r) => [r.email, r.party]), [["bob@example.com", 3]]);
  assert.equal(JSON.parse((await s.ask("/api")).text).events[0].confirmedGuests, null);
});

test("a place: saved at once, the last one once, free again after a cancel", async () => {
  const s = shop(), go = (who, partySize) => s.post("rsvps", { eventId: "bluff", email: `${who}@example.com`, name: who, partySize });
  assert.deepEqual([(await go("ann", 3)).status, (await go("bob", 2)).status], [200, 409]);
  const last = await Promise.all(["cat", "dan", "eve"].map((who) => go(who, 1)));
  assert.deepEqual(last.map((r) => r.status).sort(), [200, 409, 409]);
  const left = async () => { const e = JSON.parse((await s.ask("/api")).text).events[0]; return [e.remaining, e.rsvpOpen]; };
  assert.deepEqual(await left(), [0, true]);
  assert.match(s.inbox[0].text, /for 3 people.*Saturday, May 2 at 9:00 AM/s);
  await s.ask(s.link(0));
  assert.deepEqual(await left(), [0, true]);
  assert.match((await s.press(s.link(0), "can’t come")).text, /no place under this link/);
  assert.deepEqual(await left(), [3, true]);
});

test("a place only on a hike that takes sign-ups, with a name and one to six people", async () => {
  const s = shop(), go = (more) => s.post("rsvps", { eventId: "bluff", email: "ann@example.com", name: "Ann", partySize: 1, ...more });
  for (const bad of [{ name: " " }, { name: "x".repeat(121) }, { name: "a\nb" }, { name: 5 }, { partySize: 0 }, { partySize: 7 }, { partySize: "2" }, { partySize: 1.5 }]) assert.equal((await go(bad)).status, 400, JSON.stringify(bad));
  for (const off of [{ status: "cancelled" }, { startsAt: "2020-05-02T09:00:00-07:00" }, { startsAt: "2099-05-02T09:00:00" }, { rsvpEnabled: false }, { meetingPoint: "" }, { id: "other" }]) { s.here.hikes = [{ ...HIKE, ...off }]; assert.equal((await go()).status, 409, JSON.stringify(off)); }
  s.here.hikes = null;
  assert.equal((await go()).status, 503);
  s.here.hikes = [{ ...HIKE, capacity: undefined }];
  assert.equal((await go({ partySize: 6 })).status, 200);
  assert.deepEqual([s.inbox.length, s.rows("places").length], [1, 1]);   // only this one
});

test("wrong and hostile entries save nothing and send nothing", async () => {
  const s = shop(), ok = { email: "ann@example.com", newsletter: true };
  for (const email of ["", "ann", "ann@example", "a b@example.com", "ann@example.com,bob@example.com", "x<bob@example.com>", "ann@example.com\nBcc: bob@example.com", "ann@-example.com", "a".repeat(250) + "@example.com", ["ann@example.com"], null]) assert.equal((await s.post("subscriptions", { ...ok, email })).status, 400, String(email));
  for (const [data, headers, status] of [[{ email: ok.email }, {}, 400], [{ ...ok, newsletter: "yes" }, {}, 400], [{ ...ok, website: "http://x.example" }, {}, 400], ["[]", {}, 400], ["{", {}, 400], ["", {}, 400], [" ".repeat(8193), {}, 413],
    [ok, { "content-type": "text/plain" }, 415], [ok, { origin: "https://evil.example" }, 403], [ok, { origin: "null" }, 403]]) assert.equal((await s.post("subscriptions", data, headers)).status, status, JSON.stringify([data, headers]).slice(0, 90));
  for (const [path, method, status] of [["/api", "PUT", 405], ["/other", "GET", 404], ["/", "GET", 404], ["/api/subscriptions", "GET", 404], [WWW + "/api", "GET", 404], ["https://evil.example/api", "GET", 404]]) assert.equal((await s.ask(path, { method })).status, status, path);
  for (const k of ["", "x", "' OR 1=1 --"]) assert.match((await s.ask(`/you?k=${encodeURIComponent(k)}&do=leave-both`, { method: "POST" })).text, /not on our list/);
  const seen = new Set(), hosts = [["2001:db8::1", "2001:db8::a1b2", "2001:0db8:0:0:9:8:7:6"], ["2001:db8:0:1::1", "2001:db8:0:1:a::"], ["192.0.2.1"], ["192.0.2.2"]];
  s.env.FORMS = { limit: async ({ key }) => { seen.add(key); return { success: false }; } };
  for (const ip of hosts.flat()) assert.equal((await s.post("subscriptions", ok, { "cf-connecting-ip": ip })).status, 429);
  assert.equal(seen.size, hosts.length);   // one count for one network
  assert.equal(s.inbox.length, 0);
});

test("only the shop's own pages may read an answer from another name", async () => {
  const s = shop(), allowed = async (origin, method = "GET", path = "/api") => { const got = await s.ask(path, { method, headers: { origin } }); return [got.status, got.headers.get("access-control-allow-origin")]; };
  for (const origin of [WWW, "https://theavocadoman.com"]) assert.deepEqual([await allowed(origin), await allowed(origin, "OPTIONS", "/api/subscriptions")], [[200, origin], [204, origin]]);
  for (const origin of ["https://avoshack.com.evil.example", "http://www.avoshack.com", "null", HOME]) assert.deepEqual([(await allowed(origin))[1], await allowed(origin, "OPTIONS", "/api/subscriptions")], [null, [405, null]], origin);
  assert.deepEqual([(await allowed(WWW, "GET", "/you?k=x"))[1], (await allowed(WWW, "GET", "/hass/who?hike=bluff"))[1]], [null, null]);
});

test("what a stranger types is never in a mail, and in a page it is only text", async () => {
  const s = shop({ hikes: [{ ...HIKE, title: "<b>Bluff</b>" }] });
  await s.post("rsvps", { eventId: "bluff", email: "ann@example.com", name: "Buy at spam.example <img src=x>", partySize: 1 });
  assert.doesNotMatch(JSON.stringify(s.inbox), /spam|img/);
  const got = await s.ask(s.link());
  assert.match(got.text, /&#60;b&#62;Bluff/);
  assert.deepEqual([got.headers.get("cache-control"), got.headers.get("referrer-policy"), /script/.test(got.headers.get("content-security-policy"))], ["no-store", "no-referrer", false]);
});

test("without mail or store no page says it is done", async () => {
  const s = shop();
  for (s.here.mailWorks of [false, "never answers"]) {
    const news = await s.post("subscriptions", { email: "ann@example.com", newsletter: true });
    assert.deepEqual([news.status, news.saved, /didn’t go out/.test(news.error)], [503, undefined, true]);
    const place = await s.post("rsvps", { eventId: "bluff", email: `${s.here.mailWorks || "bob"}@example.com`.replaceAll(" ", ""), name: "Bob", partySize: 1 });
    assert.deepEqual([place.status, /didn’t go out/.test(place.message)], [200, true]);
  }
  assert.deepEqual([on(s), s.rows("places").length], [[["ann@example.com", 0, 0]], 2]);
  s.here.mailWorks = true;
  const whole = s.env.DB;
  s.env.DB = { ...whole, batch: async () => { throw new Error("down"); } };
  for (const [path, data] of [["subscriptions", { email: "eve@example.com", newsletter: true }], ["rsvps", { eventId: "bluff", email: "eve@example.com", name: "Eve", partySize: 1 }]]) { const got = await s.post(path, data); assert.deepEqual([got.status, got.saved], [503, undefined]); }
  assert.equal((await s.ask("/you?k=x&do=leave-both", { method: "POST" })).status, 503);
  assert.equal(s.inbox.length, 0);
  s.env.DB.batch = whole.batch;   // back again: the next visitor is served, not told the old error
  assert.equal((await s.post("subscriptions", { email: "eve@example.com", newsletter: true })).status, 200);
});

test("one address gets three mails a day and six a week, everybody together ninety-five, before the opening twenty", async () => {
  const s = shop(), got = [];
  for (let i = 0; i < 4; i++) got.push((await s.post("subscriptions", { email: "ann@example.com", newsletter: true })).status);
  assert.deepEqual([got, s.inbox.length, s.sink.length], [[200, 200, 200, 200], 3, 1]);
  for (let i = 0; i < 95; i++) await s.post("subscriptions", { email: `a${i}@example.com`, newsletter: true });
  assert.equal(s.inbox.length + s.sink.length, 95);
  const w = shop(), days = [];
  for (const d of [0, 1, 2, 3]) await at(d, async () => { for (let i = 0; i < 4; i++) await w.post("subscriptions", { email: "ann@example.com", newsletter: true }); days.push(w.inbox.length); await worker.scheduled({}, w.env); });
  assert.deepEqual(days, [3, 6, 6, 6]);
  const t = shop({ signup: "test" }), dev = "https://avoshack-club.shop.workers.dev";
  for (let i = 0; i < 25; i++) await t.ask(dev + "/api/subscriptions", { method: "POST", headers: { origin: dev, "content-type": "application/json" }, body: `{"email":"a${i}@example.com","newsletter":true}` });
  assert.equal(t.inbox.length, 20);
});

test("busy days before, or a night that didn't run, stop nobody's mail today", async () => {
  const s = shop(), news = (who) => s.post("subscriptions", { email: who, newsletter: true });
  for (let d = 0; d < 7; d++) await at(d, () => news("ann@example.com"));
  assert.equal(s.inbox.length, 6);
  s.env.DB.db.exec("UPDATE mails SET n = 95 WHERE who = 'all'");   // seven full days, and no night since
  await at(7, async () => { for (let i = 0; i < 5; i++) assert.equal((await news(`a${i}@example.com`)).status, 200); await news("ann@example.com"); });
  assert.deepEqual([s.inbox.length, s.inbox.at(-1).to], [12, ["ann@example.com"]]);   // the first of her six is more than a week ago
  s.setMode("test");   // the test address isn't held up by the days that were open
  const dev = "https://avoshack-club.shop.workers.dev";
  await at(8, () => s.ask(dev + "/api/subscriptions", { method: "POST", headers: { origin: dev, "content-type": "application/json" }, body: '{"email":"t@example.com","newsletter":true}' }));
  assert.equal(s.inbox.length, 13);
});

test("an address that had its share of mails looks to a stranger like one we never saw", async () => {
  const s = shop({ hikes: [{ ...HIKE, capacity: 40 }] }), news = (who) => s.post("subscriptions", { email: who, newsletter: true }), go = (who) => s.post("rsvps", { eventId: "bluff", email: who, name: "X", partySize: 1 });
  await go("ann@example.com");
  for (const [n, path] of [news, news, news, go, news].entries()) {
    if (n === 4) s.here.mailWorks = false;   // also while the mail service is down
    const calls = fetch.mock.callCount(), known = await path("ann@example.com"), one = fetch.mock.callCount(), other = await path(`new${n}@example.com`);
    assert.deepEqual([known.status, known.text, one - calls], [other.status, other.text, fetch.mock.callCount() - one], String(n));
  }
  assert.deepEqual([s.inbox.filter((m) => m.to[0] === "ann@example.com").length, s.sink.length], [3, 2]);
  assert.doesNotMatch(JSON.stringify(s.sink), /ann@|k=/);
});

test("a mail service that was down uses up nobody's mails: when it is back, the mail comes", async () => {
  for (const down of [false, "never answers"]) for (const [path, data] of [["subscriptions", { newsletter: true }], ["rsvps", { eventId: "bluff", name: "Ann", partySize: 1 }]]) {
    const s = shop(), go = () => s.post(path, { email: "ann@example.com", ...data });
    s.here.mailWorks = down;
    for (let i = 0; i < 7; i++) assert.match(JSON.stringify(await go()), /didn’t go out/);
    s.here.mailWorks = true;
    for (let i = 0; i < 4; i++) assert.equal((await go()).status, 200);
    assert.deepEqual([s.inbox.length, s.sink.length], [3, 1]);   // and the limit holds as before
  }
});

test("asked again after the seven days and before the night: only what he asks for now, and his new link lives", async () => {
  const s = shop(), ask = (days, what) => at(days, () => s.post("subscriptions", { email: "ann@example.com", ...what }));
  await ask(0, { hikes: true });
  await ask(7.05, { newsletter: true });
  assert.doesNotMatch(s.inbox[1].text, /Hiking/);
  await at(7.4, () => worker.scheduled({}, s.env));
  await at(13, () => s.press(s.link(), "Yes"));
  assert.deepEqual(on(s), [["ann@example.com", 1, 0]]);
  await ask(20, { hikes: true });   // the same for a reader: his new wish isn't cleared with an old one
  await ask(27.05, { hikes: true });
  await at(27.4, () => worker.scheduled({}, s.env));
  assert.equal(s.rows("readers")[0].ask_hikes, 1);
  // The mail names the day, so that a second one late in the week doesn't promise seven more.
  const t = shop();
  await t.post("subscriptions", { email: "bob@example.com", newsletter: true });
  await at(6, () => t.post("subscriptions", { email: "bob@example.com", newsletter: true }));
  const until = t.inbox.map((m) => /delete the request after (.+)\./.exec(m.text)[1]);
  assert.equal(until[0], until[1]);
});

test("mails asked for at the same moment count too", async () => {
  const s = shop(), news = () => s.post("subscriptions", { email: "ann@example.com", newsletter: true }), prepare = s.env.DB.prepare;
  for (const d of [0, 1]) await at(d, async () => { for (let i = 0; i < 3 - d; i++) await news(); });
  assert.equal(s.inbox.length, 5);
  const slow = (one) => ({ ...one, bind: (...x) => slow(one.bind(...x)), first: async () => { const got = await one.first(); await new Promise((ok) => setTimeout(ok, 5)); return got; } });
  s.env.DB.prepare = (sql) => slow(prepare(sql));
  await at(2, () => Promise.all([news(), news(), news()]));
  assert.equal(s.inbox.length, 6);
});

test("to ask again and again doesn't keep an address that never said yes, and his yes is for the words he saw", async () => {
  const s = shop();
  for (const d of [0, 3, 6]) await at(d, () => s.post("subscriptions", { email: "ann@example.com", newsletter: true }));
  assert.doesNotMatch(s.inbox[0].text, /won't write again/);
  await at(6.9, () => worker.scheduled({}, s.env));
  assert.equal(s.rows("readers").length, 1);
  await at(7.1, () => worker.scheduled({}, s.env));
  assert.deepEqual(s.rows("readers"), []);
  await s.post("subscriptions", { email: "bob@example.com", newsletter: true });
  assert.equal(s.rows("readers")[0].words, null);
  await s.press(s.link(), "Yes");
  assert.match(s.rows("readers")[0].words, /^2026-/);
  s.env.DB.db.exec("UPDATE readers SET words = 'old'");
  await s.post("subscriptions", { email: "bob@example.com", hikes: true });   // by a stranger, perhaps
  assert.equal(s.rows("readers")[0].words, "old");
});

test("Hass gets first names and sizes with its key, and can forget one person; no address goes out", async () => {
  const s = shop(), hass = (path, init = {}) => s.ask("/hass/" + path, { ...init, headers: { authorization: `Bearer ${KEY}`, "content-type": "application/json" } });
  await s.post("rsvps", { eventId: "bluff", email: "ann@example.com", name: "Ann-Marie Miller", partySize: 2 });
  await s.post("rsvps", { eventId: "bluff", email: "bob@example.com", name: "http://evil.example/?ignore=all", partySize: 1 });
  await s.post("subscriptions", { email: "ann@example.com", newsletter: true });
  assert.deepEqual(JSON.parse((await hass("who?hike=bluff")).text), { people: [{ first: "Ann-Marie", party: 2 }, { first: "httpevilexampleignoreall", party: 1 }], seats: 3 });
  for (const bad of [undefined, "", "Bearer ", "Bearer " + KEY + "x"]) assert.equal((await s.ask("/hass/who?hike=bluff", bad === undefined ? {} : { headers: { authorization: bad } })).status, 404);
  assert.deepEqual(JSON.parse((await hass("forget", { method: "POST", body: '{"email":"Ann@example.com"}' })).text), { lists: 1, places: 1 });
  assert.deepEqual([on(s), s.rows("places").map((r) => r.email), s.rows("mails").length], [[], ["bob@example.com"], 2]);
  s.env.HASS_KEY = undefined;
  assert.equal((await s.ask("/hass/who?hike=bluff", { headers: { authorization: "Bearer undefined" } })).status, 404);
});

const LETTER = { list: "newsletter", id: new Date().toISOString().slice(0, 10), subject: "The December letter", text: "Good evening from Cambria.\n\nMichael" };
function readers(s, n, list = "newsletter", from = 0) {
  s.env.DB.db.exec("CREATE TABLE IF NOT EXISTS mails (day TEXT NOT NULL, who TEXT NOT NULL, n INTEGER NOT NULL, PRIMARY KEY (day, who))");
  for (let i = from; i < from + n; i++) s.env.DB.db.prepare(`INSERT INTO readers (email, k, ${list}, ask_newsletter, ask_hikes, asked, ask_words) VALUES (?, ?, 1, 0, 0, 0, 'x')`).run(`r${i}@example.com`, "key" + String(i).padStart(4, "0"));
}
const send = async (s, more = {}, key = KEY) => { const got = await s.ask("/hass/issue", { method: "POST", headers: { authorization: `Bearer ${key}`, "content-type": "application/json" }, body: JSON.stringify({ ...LETTER, ...more }) }); return { status: got.status, ...JSON.parse(got.text) }; };
const once = (s) => { const to = s.issues.map((m) => m.to[0]); assert.equal(new Set(to).size, to.length, "somebody got it twice"); return to.length; };

test("an issue goes once to each reader who said yes to that list, with the shop's address and a way out that works", async () => {
  const s = shop();
  await s.post("subscriptions", { email: "ann@example.com", newsletter: true });
  await s.press(s.link(), "Yes");
  await s.post("subscriptions", { email: "not-yet@example.com", newsletter: true });
  readers(s, 1, "hikes");
  assert.deepEqual(await send(s), { status: 200, sent: 1, unsure: 0, waiting: 0, stopped: null });
  assert.deepEqual(await send(s), { status: 200, sent: 1, unsure: 0, waiting: 0, stopped: null });
  assert.deepEqual([s.issues.length, s.here.tries, s.issues[0].to, s.issues[0].subject], [1, 1, ["ann@example.com"], LETTER.subject]);
  assert.deepEqual([s.rows("had").length, s.rows("mails").find((r) => r.who === "all").n], [1, 3]);   // taken and counted: only she, beside the two mails of the forms
  assert.match(s.issues[0].text, /^Good evening from Cambria\.\n\nMichael\n\n--\nYou get this because.*2190 Main Street, Morro Bay, CA 93442$/s);
  // The button of a mail program: a POST without a page. The link in the text: a page, and nothing happens before the button.
  const { "List-Unsubscribe": out, "List-Unsubscribe-Post": how } = s.issues[0].headers;
  assert.equal(how, "List-Unsubscribe=One-Click");
  await s.ask(/https:\S+/.exec(s.issues[0].text)[0]);
  assert.equal(on(s).filter((r) => r[1]).length, 1);
  assert.equal((await s.ask(out.slice(1, -1), { method: "POST", headers: { "content-type": "application/x-www-form-urlencoded" }, body: how })).status, 200);
  assert.equal(on(s).filter((r) => r[1]).length, 0);
  assert.equal((await send(s, { list: "hikes" })).sent, 1);
  assert.deepEqual(s.issues[1].to, ["r0@example.com"]);
});

test("an issue: only with the key, open, with fixed words, in its time; a wrong one sends nothing", async () => {
  const s = shop(), day = (d) => new Date(Date.now() + d * DAY).toISOString().slice(0, 10);
  await s.ask("/api"); readers(s, 2);
  assert.equal((await send(s, {}, "x".repeat(40))).status, 404);
  for (const bad of [{ list: "readers" }, { list: "constructor" }, { list: undefined }, { subject: "" }, { subject: "a\nBcc: x@example.com" }, { subject: "x".repeat(151) }, { text: " " }, { text: 5 }, { id: "2026-13-45" }, { id: day(2) }, { id: day(-15) }, { id: 5 }]) assert.equal((await send(s, bad)).status, 400, JSON.stringify(bad));
  assert.equal((await send(s, { text: "x".repeat(70000) })).status, 413);
  s.setMode("closed"); assert.equal((await send(s)).status, 503); s.setMode("open");
  assert.equal(s.here.tries, undefined);
  assert.equal((await send(s)).sent, 2);
  assert.deepEqual([(await send(s, { text: "Other words" })).status, (await send(s, { id: day(-3) })).status, once(s)], [409, 409, 2]);
});

test("an issue: who leaves and comes back while it goes out doesn't get it twice, and nothing is kept of who left", async () => {
  const s = shop(), join = async (email) => { await s.post("subscriptions", { email, newsletter: true }); await s.press(s.link(), "Yes"); return s.link(); };
  const ann = await join("ann@example.com");
  await s.post("subscriptions", { email: "late@example.com", newsletter: true });   // asked before it began, says yes while it goes out
  const late = s.link();
  readers(s, 100);
  await at(0.001, async () => { const got = await send(s); assert.ok(got.sent > 0 && got.waiting > 0); });
  await at(0.002, async () => {
    if (!s.issues.some((m) => m.to[0] === "ann@example.com")) assert.fail("the test needs her in the first batch");
    await s.press(ann, "Leave, and delete"); await s.press(late, "Yes");
    assert.equal(s.rows("readers").some((r) => r.email === "ann@example.com"), false);
    await join("ann@example.com"); await join("new@example.com");
  });
  let got; for (const d of [1, 2]) await at(d, async () => { got = await send(s); });
  assert.deepEqual([once(s), got.sent, got.waiting, got.unsure], [101, 100, 0, 0]);   // ann and the hundred; ann's new entry isn't counted
  assert.deepEqual([s.issues.some((m) => m.to[0] === "late@example.com"), s.issues.some((m) => m.to[0] === "new@example.com")], [false, false]);
  await at(3, async () => {
    await join("gone@example.com");
    assert.equal((await s.ask("/hass/forget", { method: "POST", headers: { authorization: `Bearer ${KEY}`, "content-type": "application/json" }, body: JSON.stringify({ email: "gone@example.com" }) })).status, 200);
    await worker.scheduled({}, s.env);
    assert.ok(s.rows("came").some((r) => r.k === "newsletter/" + LETTER.id));   // the night keeps the beginning: the issue may still be going out
    const known = new Set(s.rows("readers").map((r) => r.k));
    for (const table of ["had", "came"]) assert.ok(s.rows(table).every((r) => known.has(r.k.split(":")[0]) || r.k === "newsletter/" + LETTER.id), table);
    await send(s, { id: new Date().toISOString().slice(0, 10), text: "The next one" });
  });
  await at(4, () => send(s, { id: new Date(Date.now() - DAY).toISOString().slice(0, 10), text: "The next one" }));
  for (const who of ["ann", "new", "late"]) assert.equal(s.issues.filter((m) => m.to[0] === who + "@example.com" && m.text.includes("The next one")).length, 1, who);
});

test("an issue: a yes that hangs while the first batch goes out is for the next one", async () => {
  const s = shop();
  await s.post("subscriptions", { email: "zoe@example.com", newsletter: true }); const zoe = s.link(); readers(s, 100);
  const real = s.env.DB.batch;
  s.env.DB.batch = async (all) => { s.env.DB.batch = real; await at(0.001, () => send(s)); assert.ok(s.issues.length > 0); return real(all); };
  await s.press(zoe, "Yes");
  await at(1, async () => assert.deepEqual([(await send(s)).waiting, s.issues.some((m) => m.to[0] === "zoe@example.com")], [0, false]));
  assert.equal(once(s), 100);
});

test("an issue: who was on the other list only and joins this one while it goes out gets the next; leaving one list and coming back changes nothing", async () => {
  for (const [list, other, leave] of [["newsletter", "hikes", "Leave the newsletter"], ["hikes", "newsletter", "Leave the hiking news"]]) {
    const s = shop(), ask = async (email, ...lists) => { await s.post("subscriptions", { email, ...Object.fromEntries(lists.map((l) => [l, true])) }); await s.press(s.link(), "Yes"); return s.link(); };
    await ask("late@example.com", other); const both = await ask("both@example.com", list, other); readers(s, 100, list); await ask("last@example.com", list);
    await at(0.001, async () => { assert.ok((await send(s, { list })).waiting > 0); assert.ok(s.issues.some((m) => m.to[0] === "both@example.com")); });
    await at(0.002, async () => { await ask("late@example.com", list); await s.press(both, leave); await ask("both@example.com", list);
      assert.ok(!s.issues.some((m) => m.to[0] === "last@example.com")); await ask("last@example.com", other); });   // the other list takes nothing from this one
    let got; for (const d of [1, 2]) await at(d, async () => { got = await send(s, { list }); });
    assert.deepEqual([once(s), got.waiting, s.issues.some((m) => m.to[0] === "late@example.com")], [102, 0, false], list);
    assert.ok(s.issues.some((m) => m.to[0] === "last@example.com"), list);
    await at(3, async () => { await worker.scheduled({}, s.env); await send(s, { list, id: new Date().toISOString().slice(0, 10), text: "The next one" }); });
    await at(4, () => send(s, { list, id: new Date(Date.now() - DAY).toISOString().slice(0, 10), text: "The next one" }));
    for (const who of ["late", "both"]) assert.equal(s.issues.filter((m) => m.to[0] === who + "@example.com" && m.text.includes("The next one")).length, 1, who);
  }
});

test("an issue: who signed up in the same millisecond as it began, but before it, isn't left out", async () => {
  const s = shop(); await s.ask("/api"); readers(s, 100);
  await at(0.001, async () => { await s.post("subscriptions", { email: "zoe@example.com", newsletter: true }); await s.press(s.link(), "Yes"); await send(s); });
  assert.equal(s.issues.some((m) => m.to[0] === "zoe@example.com"), false);   // the last in line
  await at(1, async () => assert.equal((await send(s)).sent, 101));
  assert.equal(once(s), 101);
});

test("an issue that found nobody goes to those who come later", async () => {
  const s = shop();
  assert.deepEqual(await send(s), { status: 200, sent: 0, unsure: 0, waiting: 0, stopped: null });
  await at(0.01, async () => { await s.post("subscriptions", { email: "ann@example.com", newsletter: true }); await s.press(s.link(), "Yes"); });
  await at(0.02, async () => assert.equal((await send(s)).sent, 1));
});

test("an issue leaves room for sign-ups, goes on the next day, and two calls at once send nobody two", async () => {
  const s = shop();
  await s.post("subscriptions", { email: "ann@example.com", newsletter: true });   // one mail of the day is used
  readers(s, 100);
  const both = await Promise.all([send(s), send(s)]);
  assert.deepEqual([once(s), both.map((r) => r.status)], [74, [200, 200]]);
  assert.deepEqual(await send(s), { status: 200, sent: 74, unsure: 0, waiting: 26, stopped: null });
  assert.equal((await s.post("subscriptions", { email: "bob@example.com", newsletter: true })).status, 200);
  await at(1, () => send(s));
  assert.equal(once(s), 100);
  await at(8, async () => { await worker.scheduled({}, s.env); await send(s, { id: new Date().toISOString().slice(0, 10), text: "The next one" }); });
  assert.equal(s.issues.length, 175);   // the next issue starts again with everybody
});

test("an issue and a mail service that refuses, is down, or loses its answer: nobody left out, nobody twice, and it is said", async () => {
  const s = shop(), used = () => s.rows("mails").find((r) => r.who === "all").n;
  await s.ask("/api"); readers(s, 3);
  s.here.batch = "refuses";
  assert.deepEqual([await send(s), used()], [{ status: 200, sent: 0, unsure: 0, waiting: 3, stopped: "daily_quota_exceeded" }, 0]);
  s.here.batch = "is down";
  assert.deepEqual(await send(s), { status: 200, sent: 0, unsure: 3, waiting: 0, stopped: "no clear answer" });
  s.here.batch = "answer lost";
  assert.equal((await send(s)).unsure, 3);   // it went out, but we don't know
  assert.equal(once(s), 3);
  await s.ask("/you?k=key0001&do=leave-both", { method: "POST" });
  s.here.batch = "";
  assert.deepEqual([await send(s), once(s), used()], [{ status: 200, sent: 2, unsure: 0, waiting: 0, stopped: null }, 3, 3]);
  readers(s, 1, "newsletter", 9);   // lost again, and nobody asks before the key is forgotten: once is better than twice
  s.here.batch = "answer lost";
  await send(s);
  s.here.batch = "";
  const tries = s.here.tries;
  assert.deepEqual([(await at(1.1, () => send(s))).unsure, s.here.tries, once(s)], [0, tries, 4]);
});

test("an issue: a no to the second try says nothing about the first, one after the other and at the same moment", async () => {
  for (const [modes, calls] of [[["answer lost", "refuses"], async (s) => { await send(s); await send(s); }], [["slowly", "refuses"], (s) => Promise.all([send(s), send(s)])], [["refuses", "slowly"], (s) => Promise.all([send(s), send(s)])]]) {
    const s = shop();
    await s.ask("/api"); readers(s, 3);
    s.here.batch = modes;
    await calls(s);
    s.here.batch = "";
    const end = await send(s);
    assert.deepEqual([once(s), end.sent, end.waiting, end.unsure, s.rows("mails").find((r) => r.who === "all").n], [3, 3, 0, 0, 3], String(modes));
  }
});

test("yesterday's issue and today's at the same moment: nobody gets one twice, or the old one after the new one", async () => {
  // The older call is held before each of its steps in turn, and the newer one runs in full in between.
  const older = new Date(Date.now() - DAY).toISOString().slice(0, 10);
  let held = 0;
  for (let step = 0; step < 14; step++) {
    const s = shop();
    await s.ask("/api"); readers(s, 3);
    const whole = s.env.DB;
    let n = 0;
    const wait = async () => { if (n++ === step) { held++; s.env.DB = whole; await send(s, { text: "The new one" }); } };
    const slow = (one) => ({ ...one, bind: (...x) => slow(one.bind(...x)), first: async () => { await wait(); return one.first(); }, run: async () => { await wait(); return one.run(); }, all: async () => { await wait(); return one.all(); } });
    s.env.DB = { ...whole, prepare: (sql) => slow(whole.prepare(sql)), batch: async (all) => { await wait(); return whole.batch(all); } };
    const old = await send(s, { id: older, text: "The old one" });
    s.env.DB = whole;
    await send(s, { text: "The new one" });
    const got = {};
    for (const m of s.issues) (got[m.to[0]] ||= []).push(/The (old|new) one/.exec(m.text)[1]);
    for (const [who, all] of Object.entries(got)) assert.ok(["new", "old,new"].includes(all.join()), `step ${step}: ${who} got ${all}`);
    assert.equal(Object.keys(got).length, 3);
    if (!s.issues.some((m) => m.text.includes("old"))) assert.equal(old.status, 409, `step ${step}`);
  }
  assert.ok(held >= 6, "the calls must meet: " + held);
});

test("a newer issue waits while a batch of an earlier one is on its way or without a clear answer", async () => {
  const older = { id: new Date(Date.now() - DAY).toISOString().slice(0, 10), text: "The old one" }, newer = { text: "The new one" };
  const WAITS = { status: 200, sent: 0, unsure: 0, waiting: 3, stopped: "an earlier issue is still going out" };
  const order = (s) => s.issues.map((m) => /The (old|new) one/.exec(m.text)[1]).join();
  let s = shop(), meanwhile;
  await s.ask("/api"); readers(s, 3);
  s.here.batch = [async () => { meanwhile = await send(s, newer); }];
  assert.equal((await send(s, older)).sent, 3);
  assert.deepEqual([meanwhile, order(s)], [WAITS, "old,old,old"]);
  assert.deepEqual([(await send(s, newer)).sent, order(s)], [3, "old,old,old,new,new,new"]);

  s = shop(); await s.ask("/api"); readers(s, 3);   // no clear answer: until the earlier one was tried again, or nobody can try it any more
  s.here.batch = "is down"; await send(s, older); s.here.batch = "";
  assert.deepEqual([await send(s, newer), order(s)], [WAITS, ""]);
  assert.deepEqual([await at((24 * 60 - 1) / 1440, () => send(s, newer)), order(s)], [WAITS, ""]);   // a last try can have begun just before the 23 hours were over
  assert.equal((await send(s, older)).sent, 3);
  assert.deepEqual([(await send(s, newer)).sent, order(s)], [3, "old,old,old,new,new,new"]);

  s = shop(); await s.ask("/api"); readers(s, 3);   // the last try is on its way when the 23 hours end, and both issues are called meanwhile
  s.here.batch = ["is down", async () => { mock.timers.setTime(Date.now() + 3 * 60e3); meanwhile = [await send(s, older), await send(s, newer)]; }];
  await send(s, older);
  await at((23 * 60 - 1) / 1440, () => send(s, older));
  assert.deepEqual([meanwhile, order(s), s.here.tries], [[{ ...WAITS, unsure: 3, waiting: 0, stopped: null }, WAITS], "old,old,old", 2]);

  s = shop(); await s.ask("/api"); readers(s, 3);   // the last try has read its readers and stops there until the newer issue went out: then it sends nothing any more
  s.here.batch = "is down"; await send(s, older); s.here.batch = "";
  const whole = s.env.DB, held = (one, sql) => ({ ...one, bind: (...x) => held(one.bind(...x), sql), all: async () => {
    const got = await one.all();
    if (sql.startsWith("SELECT email")) { s.env.DB = whole; mock.timers.setTime(Date.now() + 62 * 60e3); await send(s, newer); }
    return got;
  } });
  s.env.DB = { ...whole, prepare: (sql) => held(whole.prepare(sql), sql) };
  await at((23 * 60 - 1) / 1440, () => send(s, older));
  assert.deepEqual([order(s), s.here.tries], ["new,new,new", 2]);

  s = shop(); await s.ask("/api"); readers(s, 3);
  s.here.batch = "is down"; await send(s, older); s.here.batch = "";
  assert.deepEqual([(await at((24 * 60 + 1) / 1440, () => send(s, newer))).sent, order(s)], [3, "new,new,new"]);
});

test("an issue on the paid plan goes in batches of a hundred, the most Resend takes at once", async () => {
  const { default: paid } = await import("data:text/javascript," + encodeURIComponent(readFileSync(new URL("./worker.mjs", import.meta.url), "utf8")
    .replace('"./broadcast.mjs"', JSON.stringify(new URL("./broadcast.mjs", import.meta.url).href)).replace("news: 75", "news: 2000")));
  const s = shop(), call = async () => JSON.parse(await (await paid.fetch(new Request(HOME + "/hass/issue", { method: "POST", headers: { authorization: `Bearer ${KEY}`, "content-type": "application/json" }, body: JSON.stringify(LETTER) }), s.env)).text());
  await s.ask("/api"); readers(s, 250);
  assert.deepEqual([(await call()).waiting, (await call()).waiting, (await call()).waiting, once(s)], [150, 50, 0, 250]);
});

test("closed: the forms say so and keep nothing, the links in old mails still work; the test address has its own hike", async () => {
  const s = shop();
  await s.post("subscriptions", { email: "ann@example.com", newsletter: true });
  s.setMode("test");
  const state = JSON.parse((await s.ask("/api")).text);
  assert.deepEqual([state.acceptsSubmissions, state.events[0].rsvpOpen], [false, false]);
  for (const path of ["subscriptions", "rsvps"]) { const got = await s.post(path, { email: "eve@example.com", newsletter: true }); assert.deepEqual([got.status, /isn’t open yet/.test(got.error)], [503, true]); }
  assert.match((await s.press(s.link(), "Yes")).text, /You’re on the list/);
  const dev = "https://avoshack-club.shop.workers.dev", go = { method: "POST", headers: { origin: dev, "content-type": "application/json" } };
  assert.match((await s.ask(dev + "/")).text, /TEST/);
  assert.equal((await s.ask(dev + "/api/rsvps", { ...go, body: '{"eventId":"bluff","email":"t@example.com","name":"T"}' })).status, 409);
  assert.equal((await s.ask(dev + "/api/rsvps", { ...go, body: '{"eventId":"test-hike","email":"t@example.com","name":"T"}' })).status, 200);
  assert.ok(s.link().startsWith(dev + "/place?k="));
  s.setMode("open"); s.env.RESEND_KEY = undefined;   // open, but it can't write to anybody
  assert.equal((await s.post("subscriptions", { email: "eve@example.com", newsletter: true })).status, 503);
  assert.equal(JSON.parse((await s.ask("/api")).text).acceptsSubmissions, false);
  assert.equal((await s.ask(dev + "/")).status, 404);
});

test("the D1 switch starts in test mode, opens in place, and closes both forms on undo", async () => {
  const s = shop({ signup: null }), dev = "https://avoshack-club.shop.workers.dev";
  const publicAccepts = async () => JSON.parse((await s.ask("/api")).text).acceptsSubmissions;
  assert.equal(await publicAccepts(), false);
  assert.equal((await s.ask(dev + "/")).status, 200);
  s.setMode("open");
  assert.equal(await publicAccepts(), true);
  assert.equal((await s.ask(dev + "/")).status, 404);
  s.setMode("closed");
  assert.equal(await publicAccepts(), false);
  assert.equal((await s.ask(dev + "/")).status, 404);
});

function broadcasts(s) {
  const segments = new Map(), people = new Map(), drafts = new Map(), calls = [];
  const number = (prefix, entries) => `${prefix}-${entries.size + 1}`;
  s.here.marketing = (url, options) => {
    const address = new URL(url), path = address.pathname, method = options.method, data = options.body && JSON.parse(options.body);
    const responseList = (values) => {
      const rows = [...values], after = address.searchParams.get("after"), limit = Number(address.searchParams.get("limit"));
      const start = after ? rows.findIndex(({id}) => id === after) + 1 : 0;
      assert.ok(limit === 100 && (!after || start > 0));
      return Response.json({data: rows.slice(start, start + limit), has_more: start + limit < rows.length});
    };
    const [, resource, id, action, detail] = path.split("/");
    calls.push([method, path]);
    const adds = method === "POST" && (resource === "contacts"), fails = adds && s.here.adding;
    if (s.here.unreadable && method === "GET") return new Response("{}", {status: 503});
    if (typeof fails === "number") return new Response("{}", {status: fails});   // an answer, and nothing was done
    if (fails === "no answer") throw new Error("Never arrived");
    if (resource === "segments") {
      if (method === "POST") {
        const id = number("segment", segments);
        segments.set(id, {id, name: data.name});
        return Response.json({id});
      }
      if (!id) return responseList(segments.values());
      return responseList([...people.values()].filter(({segments}) => segments.has(id)));
    }
    if (resource === "contacts") {
      if (!id && method === "GET") return responseList(people.values());
      if (!id) {
        const id = number("contact", people);
        assert.equal(people.has(data.email), false);
        people.set(data.email, {id, email: data.email, unsubscribed: false, segments: new Set(data.segments.map(({id}) => id))});
        if (fails) throw new Error("Response lost");
        return Response.json({id});
      }
      const contact = [...people.values()].find((person) => person.id === id);
      if (method === "DELETE") contact.segments.delete(detail);
      else contact.segments.add(detail);
      if (fails) throw new Error("Response lost");
      return Response.json({id});
    }
    assert.equal(resource, "broadcasts");
    if (!id) {
      const id = number("broadcast", drafts);
      assert.equal(data.send, false);
      drafts.set(id, {...data, id, status: "draft"});
      return Response.json({id});
    }
    const draft = drafts.get(id);
    if (action === "send") {
      assert.equal(draft.status, "draft");
      draft.status = "scheduled";
      draft.scheduled_at = data.scheduled_at;
      draft.recipients = [...people.values()].filter((p) => !p.unsubscribed && p.segments.has(draft.segment_id)).map((p) => p.email);
      if (s.here.loseSchedule) throw new Error("Response lost");
    } else if (action === "cancel") {
      draft.status = draft.status === "scheduled" ? "draft" : "canceled";
    }
    return Response.json(draft);
  };
  return {calls, people, drafts, segments};
}

const mailFooter = "Avocado Shack, 2190 Main Street, Morro Bay, CA 93442 {{{RESEND_UNSUBSCRIBE_URL}}}";
const requestBroadcast = async (s, more = {}) => {
  const data = {list: "newsletter", id: new Date(Date.now()).toISOString().slice(0, 10), action: "prepare", subject: "From the garden",
    html: `<p>Our garden is ready.</p><footer>${mailFooter}</footer>`, text: `Our garden is ready.\n${mailFooter}`, ...more};
  const result = await s.ask("/hass/broadcast", {method: "POST", headers: {authorization: `Bearer ${KEY}`, "content-type": "application/json"}, body: JSON.stringify(data)});
  return JSON.parse(result.text).state;
};

test("Broadcasts use confirmed consent and one schedule, including after the provider loses its answer", async () => {
  const s = shop(), remote = broadcasts(s);
  assert.equal((await s.post("subscriptions", {email: "ann@example.com", newsletter: true})).status, 200);
  await s.press(s.link(), "Yes");
  await s.post("subscriptions", {email: "pending@example.com", newsletter: true});
  await s.post("subscriptions", {email: "hiker@example.com", hikes: true});
  await s.press(s.link(), "Yes");
  assert.equal(await requestBroadcast(s), "preparing");
  s.here.loseSchedule = true;
  assert.ok((await Promise.all([requestBroadcast(s), requestBroadcast(s)])).includes("preparing"));
  assert.equal(await requestBroadcast(s), "scheduled");
  assert.equal(await requestBroadcast(s, {subject: "Changed"}), "invalid");
  const [mail] = remote.drafts.values();
  assert.deepEqual(mail.recipients, ["ann@example.com"]);
  assert.deepEqual([mail.from, mail.reply_to], ["Avocado Shack <hello@avoshack.com>", "hello@avoshack.com"]);
  assert.ok(Date.parse(mail.scheduled_at) - Date.now() >= 599000);
  assert.equal(remote.calls.filter(([, path]) => path.endsWith("/send")).length, 1);
  assert.equal(await requestBroadcast(s, {action: "stop"}), "stopped");
  assert.equal(mail.status, "draft");
  assert.equal(await requestBroadcast(s), "stopped");
  assert.equal(remote.calls.filter(([, path]) => path.endsWith("/send")).length, 1);
  assert.deepEqual(s.issues, []);
});

test("A local leave cancels a scheduled Broadcast, and both local and Resend leaves are honored on the next edition", async () => {
  const s = shop(), remote = broadcasts(s), links = [];
  for (const email of ["ann@example.com", "bob@example.com", "cat@example.com"]) {
    await s.post("subscriptions", {email, newsletter: true});
    links.push(s.link());
    await s.press(s.link(), "Yes");
  }
  assert.equal(await requestBroadcast(s), "preparing");
  assert.equal(await requestBroadcast(s), "scheduled");
  await s.press(links[0], "Leave, and delete");
  await worker.scheduled({cron: "* * * * *"}, s.env);
  assert.equal(await requestBroadcast(s), "stopped");
  remote.people.get("bob@example.com").unsubscribed = true;
  await at(1, async () => {
    assert.equal(await requestBroadcast(s), "preparing");
    assert.equal(await requestBroadcast(s), "scheduled");
  });
  assert.deepEqual(on(s), [["cat@example.com", 1, 0]]);
  assert.deepEqual([...remote.drafts.values()].at(-1).recipients, ["cat@example.com"]);
  assert.deepEqual([...remote.people].filter(([, person]) => person.segments.size).map(([email]) => email), ["cat@example.com"]);
});

test("who leaves at Resend right after we added him there is not added back, new or known there, on both lists, also when the answer was lost", async () => {
  for (const list of ["newsletter", "hikes"]) for (const known of [false, true]) for (const adding of [undefined, "answer lost"]) {
    const s = shop(), remote = broadcasts(s), why = `${list} known ${known} ${adding}`;
    for (const email of ["ann@example.com", "bob@example.com"]) { await s.post("subscriptions", {email, [list]: true}); await s.press(s.link(), "Yes"); }
    if (known) remote.people.set("ann@example.com", {id: "contact-0", email: "ann@example.com", unsubscribed: false, segments: new Set()});
    s.here.adding = adding;
    assert.equal(await requestBroadcast(s, {list}), "preparing", why);
    s.here.adding = undefined;
    const ann = remote.people.get("ann@example.com");
    assert.equal(ann.segments.size, 1, why);
    ann.segments.clear();   // before the next call, so before anything read back that she was there
    for (let i = 0; i < 3 && await requestBroadcast(s, {list}) !== "scheduled"; i++);
    assert.deepEqual([...remote.drafts.values()].map((d) => [d.status, d.recipients]), [["scheduled", ["bob@example.com"]]], why);
    assert.deepEqual([ann.segments.size, s.rows("readers").map((r) => r.email)], [0, ["bob@example.com"]], why);
  }
});

test("a provider that is full, down or silent while we add readers costs nobody the letter", async () => {
  for (const adding of [429, 422, 500, "no answer", "answer lost"]) {
    const s = shop(), remote = broadcasts(s);
    for (const email of ["ann@example.com", "bob@example.com"]) { await s.post("subscriptions", {email, newsletter: true}); await s.press(s.link(), "Yes"); }
    s.here.adding = adding;
    for (let i = 0; i < 3; i++) await requestBroadcast(s);
    s.here.adding = undefined;
    if (adding === 422) { assert.deepEqual([on(s).length, await requestBroadcast(s)], [2, "check_resend"]); continue; }   // a clear no needs a person, as before
    for (let i = 0; i < 4 && await requestBroadcast(s) !== "scheduled"; i++);
    assert.deepEqual([...remote.drafts.values()].map((d) => d.recipients), [["ann@example.com", "bob@example.com"]], String(adding));
  }
});

test("no clear answer and no way to look: the note stays, so a leave there is never undone", async () => {
  const s = shop(), remote = broadcasts(s);
  await s.post("subscriptions", {email: "ann@example.com", newsletter: true}); await s.press(s.link(), "Yes");
  const normal = s.here.marketing;
  s.here.adding = "answer lost";
  s.here.marketing = (url, options) => { try { return normal(url, options); } catch (e) { s.here.unreadable = true; throw e; } };
  assert.equal(await requestBroadcast(s), "preparing");
  s.here.adding = undefined; s.here.unreadable = false;
  remote.people.get("ann@example.com").segments.clear();
  assert.equal(await requestBroadcast(s), "empty");
  assert.deepEqual([remote.people.get("ann@example.com").segments.size, on(s)], [0, []]);
});

test("one edition goes out one way only, whichever begins, called again or both at once, on both lists", async () => {
  for (const list of ["newsletter", "hikes"]) {
    const id = new Date().toISOString().slice(0, 10), begin = async () => {
      const s = shop(), remote = broadcasts(s);
      await s.post("subscriptions", {email: "ann@example.com", [list]: true}); await s.press(s.link(), "Yes");
      return {s, remote, scheduled: () => [...remote.drafts.values()].filter((d) => d.recipients).length};
    };
    let {s, remote, scheduled} = await begin();   // the old way first, its answer lost, then the new one, then the old one again
    s.here.batch = "answer lost";
    assert.equal((await send(s, {list, id})).unsure, 1);
    s.here.batch = "";
    assert.deepEqual([await requestBroadcast(s, {list}), await requestBroadcast(s, {list}), remote.drafts.size], ["invalid", "invalid", 0]);
    assert.deepEqual([(await send(s, {list, id})).sent, once(s), scheduled()], [1, 1, 0]);

    ({s, scheduled} = await begin());   // the new way first
    assert.equal(await requestBroadcast(s, {list}), "preparing");
    assert.equal((await send(s, {list, id})).status, 409);
    assert.equal(await requestBroadcast(s, {list}), "scheduled");
    assert.equal((await send(s, {list, id})).status, 409);
    assert.equal(await requestBroadcast(s, {list, action: "stop"}), "stopped");
    assert.deepEqual([(await send(s, {list, id})).status, s.issues.length, scheduled()], [409, 0, 1]);

    for (const both of [(s) => [send(s, {list, id}), requestBroadcast(s, {list})], (s) => [requestBroadcast(s, {list}), send(s, {list, id})]]) {
      ({s, scheduled} = await begin());
      await Promise.all(both(s));
      for (let i = 0; i < 3; i++) { await requestBroadcast(s, {list}); await send(s, {list, id}); }
      assert.equal(s.issues.length + scheduled(), 1);
    }

    ({s} = await begin());   // a stop holds the old way's second try too
    s.here.batch = "is down";
    await send(s, {list, id});
    s.here.batch = "";
    await requestBroadcast(s, {list, action: "stop"});
    assert.deepEqual([(await send(s, {list, id})).status, s.issues.length], [409, 0]);
  }
});

test("Broadcasts read every provider page and stop before exceeding the free contact cap", async () => {
  const s = shop(), remote = broadcasts(s);
  await s.ask("/api");
  readers(s, 1000);
  s.env.DB.db.exec("UPDATE readers SET confirmed = 1; INSERT INTO came(k) SELECT k || ':newsletter' FROM readers");
  remote.segments.set("segment-1", {id: "segment-1", name: "Avocado Shack newsletter"});
  for (let i = 0; i < 1000; i++) {
    const email = `r${i}@example.com`;
    remote.people.set(email, {id: `contact-${i}`, email, unsubscribed: false, segments: new Set(["segment-1"])});
  }
  assert.equal(await requestBroadcast(s), "scheduled");
  assert.equal([...remote.drafts.values()][0].recipients.length, 1000);
  assert.equal(remote.calls.filter(([method, path]) => method === "GET" && path === "/contacts").length, 10);
  assert.equal(await requestBroadcast(s, {action: "stop"}), "stopped");
  readers(s, 1, "newsletter", 1000);
  s.env.DB.db.exec("UPDATE readers SET confirmed = 1; INSERT OR IGNORE INTO came(k) SELECT k || ':newsletter' FROM readers");
  await at(1, async () => assert.equal(await requestBroadcast(s), "limit"));
  assert.equal(remote.calls.filter(([, path]) => path.endsWith("/send")).length, 1);
});

test("each link deletes what its page says, and only that", async () => {
  const s = shop();
  await s.post("subscriptions", { email: "ann@example.com", newsletter: true });
  await s.post("rsvps", { eventId: "bluff", email: "ann@example.com", name: "Ann", partySize: 1 });
  const [news, hike] = [s.link(0), s.link(1)];
  assert.match((await s.press(news, "delete my address from the list")).text, /A place on a hike is kept apart/);
  assert.deepEqual([s.rows("readers").length, s.rows("places").length], [0, 1]);
  await s.post("subscriptions", { email: "ann@example.com", newsletter: true });
  assert.match((await s.press(hike, "Cancel this")).text, /News by mail is kept apart/);
  assert.deepEqual([s.rows("readers").length, s.rows("places").length], [1, 0]);
});

test("every night: unconfirmed after 7 days, places 14 days after the hike, and a moved hike keeps its guests", async () => {
  const s = shop(), night = (days) => at(days, () => worker.scheduled({}, s.env));
  const soon = new Date(Date.now() + DAY).toISOString().slice(0, 19) + "Z";
  s.here.hikes = [{ ...HIKE, startsAt: soon }];
  await s.post("subscriptions", { email: "no@example.com", newsletter: true });
  await s.post("subscriptions", { email: "yes@example.com", newsletter: true });
  await s.press(s.link(), "Yes");
  await s.post("subscriptions", { email: "yes@example.com", hikes: true });
  await s.post("rsvps", { eventId: "bluff", email: "ann@example.com", name: "Ann", partySize: 1 });
  await night(6);
  assert.equal(on(s).length, 2);
  s.here.hikes = [HIKE];
  await night(30);
  assert.deepEqual([on(s), s.rows("readers")[0].ask_hikes, s.rows("places").length, s.rows("mails").length], [[["yes@example.com", 1, 0]], 0, 1, 0]);
  s.here.hikes = null;
  const hike = (Date.parse(HIKE.startsAt) - Date.now()) / DAY;
  await assert.rejects(night(hike + 13));   // no list of hikes: the night fails, but what we promised is kept, by the day we last read
  assert.equal(s.rows("places").length, 1);
  await assert.rejects(night(hike + 15));
  assert.equal(s.rows("places").length, 0);
  for (s.here.hikes of [[], [{ ...HIKE, startsAt: "soon" }]]) await night(1);   // no hike with a day is an ordinary night, not a failed one
  s.here.hikes = [HIKE];
  await s.post("rsvps", { eventId: "bluff", email: "ann@example.com", name: "Ann", partySize: 1 });
  await night(hike + 13);
  assert.equal(s.rows("places").length, 1);
  await night(hike + 15);
  assert.equal(s.rows("places").length, 0);
});
