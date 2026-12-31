// The club service at club.avoshack.com: newsletter and hike news sign-up, hike places, and the two links in our mails (AGE-10269, README.md).
// The rules for a sign-up and a place are those of storefront-mockup/community-server.py. What the page may say comes only from what was read back or answered.
// Nothing a visitor typed is ever put in a mail or logged. An issue goes out only when Hass asks for it with its key, once to each reader who said yes. A link's key is the only way to a person's own entry; it was sent to that address alone.

import { broadcast, BROADCAST_TABLES, stopBroadcasts, stopOnLeave } from "./broadcast.mjs";

const DAY = 86400e3, MOST = 8192, WORDS = "2026-12-30";   // WORDS: the version of the text on the form that he agreed to
const MAILS = { day: 3, week: 6, all: 95, news: 75, test: 20 };   // to one address in a day and in seven days; to everybody in a day (Resend's free plan stops at 100); up to where an issue may fill the day, so that sign-ups still get their mail; and before the forms open
const KEEP = { asked: 7, hike: 14 };   // days: a sign-up nobody confirmed, a place after its hike. README and the privacy words say the same
const NOBODY = "delivered@resend.dev";   // resend.com/docs/dashboard/emails/send-test-emails
const SHOP = "Avocado Shack, 2190 Main Street, Morro Bay, CA 93442", FROM = "Avocado Shack <hello@avoshack.com>";
const TABLES = [
  ...BROADCAST_TABLES,
  "CREATE TABLE IF NOT EXISTS club_settings (id INTEGER PRIMARY KEY CHECK (id = 1), signup TEXT NOT NULL CHECK (signup IN ('test', 'open', 'closed')))",
  "INSERT OR IGNORE INTO club_settings VALUES (1, 'test')",
  "CREATE TABLE IF NOT EXISTS readers (email TEXT PRIMARY KEY, k TEXT NOT NULL UNIQUE, newsletter INTEGER NOT NULL DEFAULT 0, hikes INTEGER NOT NULL DEFAULT 0, ask_newsletter INTEGER NOT NULL, ask_hikes INTEGER NOT NULL, asked INTEGER NOT NULL, ask_words TEXT NOT NULL, confirmed INTEGER, words TEXT)",
  "CREATE TABLE IF NOT EXISTS places (hike TEXT NOT NULL, email TEXT NOT NULL, k TEXT NOT NULL UNIQUE, name TEXT NOT NULL, party INTEGER NOT NULL CHECK(party BETWEEN 1 AND 6), title TEXT NOT NULL, starts INTEGER NOT NULL, at INTEGER NOT NULL, PRIMARY KEY (hike, email))",
  "CREATE TABLE IF NOT EXISTS mails (day TEXT NOT NULL, who TEXT NOT NULL, n INTEGER NOT NULL, PRIMARY KEY (day, who))",
  "CREATE TABLE IF NOT EXISTS issues (list TEXT NOT NULL, id TEXT NOT NULL, words TEXT NOT NULL, PRIMARY KEY (list, id))",
  "CREATE TABLE IF NOT EXISTS had (k TEXT NOT NULL, list TEXT NOT NULL, id TEXT NOT NULL, batch TEXT NOT NULL, at INTEGER NOT NULL, again INTEGER NOT NULL, sure INTEGER NOT NULL, PRIMARY KEY (k, list))",   // the last issue each reader got
  // The order of things: each yes to a list, as "k:list", and the beginning of each issue, as "list/id", draw one running number, in the transaction that makes them. An issue goes to those whose yes came before its beginning.
  // Who leaves is forgotten; if he comes back, his new yes is for the next issue, so he never gets one twice.
  "CREATE TABLE IF NOT EXISTS came (n INTEGER PRIMARY KEY AUTOINCREMENT, k TEXT NOT NULL UNIQUE)",
];
const SAFE = { "cache-control": "no-store", "x-content-type-options": "nosniff", "x-robots-tag": "noindex, nofollow", "referrer-policy": "no-referrer" };
const NOT_SURE = "We can’t tell whether that was saved. Please try again in a few minutes.";
const NOT_OPEN = "Online signup isn’t open yet, so nothing was sent or saved. Please say hello at the Shack instead.";

class Told extends Error { constructor(status, words) { super(words); this.status = status; } }   // words a visitor may see as they are

const json = (data, status = 200) => new Response(JSON.stringify(data), { status, headers: { ...SAFE, "content-type": "application/json; charset=utf-8" } });
const esc = (s) => String(s).replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
const newKey = () => btoa(String.fromCharCode(...crypto.getRandomValues(new Uint8Array(32)))).replace(/[+/=]/g, (c) => ({ "+": "-", "/": "_", "=": "" })[c]);
const print = async (s) => [...new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(s)))].map((b) => b.toString(16).padStart(2, "0")).join("");
const when = (ms) => new Date(ms).toLocaleString("en-US", { timeZone: "America/Los_Angeles", weekday: "long", month: "long", day: "numeric", hour: "numeric", minute: "2-digit" });

const made = new WeakMap();
async function store(env) {
  if (!made.has(env.DB)) made.set(env.DB, env.DB.batch(TABLES.map((t) => env.DB.prepare(t))));
  try { await made.get(env.DB); } catch (e) { made.delete(env.DB); throw e; }
  return env.DB;
}

async function signupMode(env) {
  const db = await store(env);
  return (await db.prepare("SELECT signup FROM club_settings WHERE id = 1").first())?.signup;
}

// ---- hikes: the shop's public list, as Hass published it

const starts = (e) => (/T\d\d:\d\d(:\d\d)?(Z|[+-]\d\d:\d\d)$/.test(e.startsAt) ? Date.parse(e.startsAt) : NaN);   // without a zone it is no time
const bookable = (e) => e.status === "scheduled" && starts(e) > Date.now() && !!e.meetingPoint && e.rsvpEnabled === true;
const limit = (e) => (Number.isInteger(e.capacity) && e.capacity > 0 ? e.capacity : null);

async function club(env, test) {
  // On the test address there is one made-up hike, so that a test never takes a real place.
  if (test) return { clubName: "TEST", events: [{ id: "test-hike", title: "Test hike", status: "scheduled", rsvpEnabled: true, capacity: 3, meetingPoint: "The Shack", startsAt: new Date(Date.now() + 7 * DAY).toISOString().slice(0, 11) + "17:00:00Z" }], routeIdeas: [] };
  const got = await fetch(env.HIKES, { signal: AbortSignal.timeout(8000) });
  const data = got.ok ? await got.json() : null;
  if (!Array.isArray(data?.events)) throw new Error("hikes");
  return data;
}

// ---- mail

async function mail(env, to, subject, lines) {
  // True only when Resend took it. The address is counted by its fingerprint, so that it is really gone when somebody leaves.
  const db = await store(env), day = new Date().toISOString().slice(0, 10);
  // Counted in the statement that writes, so that mails asked for at the same moment count too. The seven days are counted here and don't wait for the night.
  const count = (who, most, week = Number.MAX_SAFE_INTEGER) => db.prepare(`INSERT INTO mails SELECT ?1, ?2, 1 WHERE (SELECT COALESCE(SUM(n), 0) FROM mails WHERE who = ?2 AND day > date(?1, '-7 days')) < ?4
    ON CONFLICT DO UPDATE SET n = n + 1 WHERE n < ?3 RETURNING n`).bind(day, who, most, week).first();
  if (!await count("all", await signupMode(env) === "open" ? MAILS.all : MAILS.test)) return false;   // the same for every address, and a limit of the day only
  // An address that had its share gets nothing, and the visitor must not notice: it would tell him that we know the address. So the same call
  // is made, as long and as likely to fail, with an empty mail to the address Resend keeps for tests.
  const one = await print(to), counted = await count(one, MAILS.day, MAILS.week);
  if (!counted) [to, subject, lines] = [NOBODY, "Not sent: enough mails to one address", []];
  try {
    const got = await fetch("https://api.resend.com/emails", {
      method: "POST", signal: AbortSignal.timeout(10000), headers: { authorization: `Bearer ${env.RESEND_KEY}`, "content-type": "application/json" },
      body: JSON.stringify({ from: FROM, reply_to: "hello@avoshack.com", to: [to], subject, text: [...lines, "", "--", SHOP].join("\n") }),
    });
    if (got.ok && typeof (await got.json()).id === "string") return true;
  } catch { /* no answer is a no */ }
  // A mail that didn't go is no share used up. Else the page would later speak of our mail, and there is none. The day's total keeps it.
  if (counted) await db.prepare("UPDATE mails SET n = n - 1 WHERE day = ? AND who = ?").bind(day, one).run();
  return false;
}

// ---- the forms

async function form(request, most = MOST) {
  if ((request.headers.get("content-type") || "").split(";")[0].trim().toLowerCase() !== "application/json") throw new Told(415, "Please use the form on the page.");
  const reader = request.body?.getReader(), text = new TextDecoder();
  let all = "", size = 0;
  for (let part; reader && !(part = await reader.read()).done;) {   // counted, not believed: a length can be missing or wrong
    if ((size += part.value.byteLength) > most) { reader.cancel().catch(() => {}); throw new Told(413, "Please use the form on the page."); }
    all += text.decode(part.value, { stream: true });
  }
  let data = null;
  try { data = JSON.parse(all); } catch { /* the line below says it */ }
  if (!data || typeof data !== "object" || Array.isArray(data)) throw new Told(400, "Please use the form on the page.");
  return data;
}

function address(value) {
  // What a browser takes as an address, with a dot in the domain. No < > , or quotes: they would mean more than one address to a mailer.
  const one = typeof value === "string" ? value.trim().toLowerCase() : "";
  if (one.length > 254 || !/^[a-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$/.test(one)) throw new Told(400, "Please enter a valid email address.");
  return one;
}

async function join(env, data, home) {
  const to = address(data.email), letter = +(data.newsletter === true), hikes = +(data.hikes === true);
  if (!letter && !hikes) throw new Told(400, "Choose at least one kind of update.");
  const row = await (await store(env)).prepare(`INSERT INTO readers (email, k, ask_newsletter, ask_hikes, asked, ask_words) VALUES (?1, ?2, ?3, ?4, ?5, ?6)
    ON CONFLICT(email) DO UPDATE SET ask_newsletter = MAX(ask_newsletter AND asked >= ?7, ?3) AND NOT newsletter, ask_hikes = MAX(ask_hikes AND asked >= ?7, ?4) AND NOT hikes,
      asked = CASE WHEN (ask_newsletter OR ask_hikes) AND asked >= ?7 THEN asked ELSE ?5 END, ask_words = ?6 RETURNING *`)   // to ask again doesn't start the seven days again; what is older is gone, also before the night
    .bind(to, newKey(), letter, hikes, Date.now(), WORDS, Date.now() - KEEP.asked * DAY).first();
  const link = `${home}/you?k=${row.k}`;
  const sent = await mail(env, to, ...(row.ask_newsletter || row.ask_hikes
    ? ["Please confirm: news from the Avocado Shack", ["Somebody, we hope you, asked us to send this address:", ...lists(row, "ask_").map((l) => `- ${l}`), "", "To say yes, open this link and press the button:", link, "",
      `If it wasn't you, do nothing. You are not on any list by this mail, and we delete the request after ${when(row.asked + KEEP.asked * DAY)}.`]]
    : ["You are on our list already", ["This address already gets:", ...lists(row).map((l) => `- ${l}`), "", "To leave, open this link:", link]]));
  // The same answer whether or not we know the address: the page must not tell a stranger who is on the list.
  if (!sent) throw new Told(503, "Our mail didn’t go out, so this sign-up isn’t done yet. Please try again tomorrow.");
  return json({ saved: true, message: `Almost done. Open the link in our mail to finish. ${NO_MAIL} use an earlier one, or try again in a few days.` });
}

// True for everybody, also for an address that had its share.
const NO_MAIL = "No mail? We send only a few to one address, so please";
const lists = (row, ask = "") => [row[ask + "newsletter"] && "Michael's newsletter", row[ask + "hikes"] && "News of the North Coast Hiking Club"].filter(Boolean);

async function place(env, data, home, test) {
  const { events } = await club(env, test), hike = events.find((e) => e.id === data.eventId);
  if (!hike || !bookable(hike)) throw new Told(409, "This hike is not accepting RSVPs.");
  const to = address(data.email), name = typeof data.name === "string" ? data.name.trim() : "", party = data.partySize ?? 1;
  if (!name || name.length > 120 || /[\x00-\x1f\x7f]/.test(name)) throw new Told(400, "Please enter your name (up to 120 characters).");
  if (!Number.isInteger(party) || party < 1 || party > 6) throw new Told(400, "Choose between one and six people.");
  const db = await store(env);
  // One statement gives the place, so two people can't both get the last one. The answer hangs only on whether the group fits, never on whether this
  // address has a place already: that would tell a stranger who will be on the hike.
  const [{ results: [{ n: taken }] }] = await db.batch([db.prepare("SELECT COALESCE(SUM(party), 0) AS n FROM places WHERE hike = ?").bind(hike.id), db.prepare(`INSERT INTO places SELECT ?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8
    WHERE ?9 IS NULL OR (SELECT COALESCE(SUM(party), 0) FROM places WHERE hike = ?1) + ?5 <= ?9 ON CONFLICT(hike, email) DO NOTHING`)
    .bind(hike.id, to, newKey(), name, party, String(hike.title), starts(hike), Date.now(), limit(hike))]);
  if (limit(hike) !== null && taken + party > limit(hike)) throw new Told(409, "There aren’t enough places left for that group. If you signed up before, your place is safe: look for our mail.");
  const row = await db.prepare("SELECT * FROM places WHERE hike = ? AND email = ?").bind(hike.id, to).first();
  if (!row) throw new Error("not saved");
  const sent = await mail(env, to, `Your place: ${row.title}`, [`You have a place on this hike, for ${row.party} ${row.party > 1 ? "people" : "person"}:`, row.title, when(starts(hike)), `Meet: ${hike.meetingPoint}`,
    "", "Can't come? Open this link and press the button, so that somebody else can:", `${home}/place?k=${row.k}`, "", `We delete this sign-up, with your name and address, ${KEEP.hike} days after the hike.`]);
  // An address that had a place already keeps it as it was, and only its mail says so.
  return json({ saved: true, message: sent ? `You have a place. Our mail says for how many people, and has a link to cancel. ${NO_MAIL} ask us at the Shack.`
    : "You have a place, but our mail didn’t go out. If you can’t come, please tell us at the Shack." });
}

async function state(env, open, test) {
  // The places left, and not how many people come: README, "Known limits".
  const data = await club(env, test), { results } = await (await store(env)).prepare("SELECT hike, SUM(party) AS n FROM places GROUP BY hike").all();
  const taken = new Map(results.map((r) => [r.hike, r.n]));
  return json({ ...data, emailConnected: !!env.RESEND_KEY, acceptsSubmissions: open, events: data.events.map((e) => ({ ...e, confirmedGuests: null,
    remaining: limit(e) === null ? null : Math.max(0, limit(e) - (taken.get(e.id) || 0)), rsvpOpen: open && bookable(e) })) });
}

// ---- the pages behind the links in our mails. To open one changes nothing (mail programs open links to check them); a button does.

const page = (title, body, status = 200, script = "") => new Response(`<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>${esc(title)} · Avocado Shack</title>
<style>body{margin:0;background:#fbf8ef;color:#24331f;font:18px/1.5 Georgia,serif}main{max-width:32rem;margin:0 auto;padding:2.5rem 1.25rem}h1{font-size:1.7rem;line-height:1.2}button{font:inherit;font-weight:700;min-height:48px;padding:.6rem 1.2rem;margin:.4rem 0;border:2px solid #2f5130;border-radius:6px;background:#2f5130;color:#fff;cursor:pointer}button.quiet{background:none;color:#2f5130}button:focus-visible,input:focus-visible,a:focus-visible{outline:3px solid #b8571b;outline-offset:3px}label{display:block;margin:.8rem 0}input:not([type=checkbox]){display:block;box-sizing:border-box;width:100%;font:inherit;padding:.6rem;border:1px solid #6b7564;border-radius:6px}.test{background:#ffe08a;padding:.6rem 1.25rem;font-weight:700}.hp{position:absolute;left:-999rem}a{color:#2f5130}</style></head>
<body><main><p><strong>Avocado Shack</strong>, Morro Bay</p><h1>${esc(title)}</h1>${body}<p><a href="https://www.avoshack.com/">Avocado Shack</a><br>2190 Main Street, Morro Bay</p></main>${script}</body></html>`,
{ status, headers: { ...SAFE, "content-type": "text/html; charset=utf-8", "content-security-policy": `default-src 'none'; style-src 'unsafe-inline'; ${script ? "script-src 'self'; connect-src 'self'; " : ""}form-action 'self'; base-uri 'none'; frame-ancestors 'none'` } });
const button = (path, k, act, words, quiet = "") => `<form method="post" action="${path}?k=${encodeURIComponent(k)}&amp;do=${act}"><button${quiet && ' class="quiet"'}>${words}</button></form>`;

async function you(env, k, act) {
  const db = await store(env);
  // "join-10" confirms only what the page showed when he pressed, not what somebody may have asked for since.
  const yes = /^join-([01])([01])$/.exec(act), no = { "leave-newsletter": [1, 0], "leave-hikes": [0, 1], "leave-both": [1, 1] }[act];
  if (yes) await db.batch([
    db.prepare(`INSERT INTO came (k) SELECT k || ':newsletter' FROM readers WHERE k = ?1 AND ?2 AND ask_newsletter AND NOT newsletter
      UNION ALL SELECT k || ':hikes' FROM readers WHERE k = ?1 AND ?3 AND ask_hikes AND NOT hikes ON CONFLICT DO NOTHING`).bind(k, +yes[1], +yes[2]),
    db.prepare("UPDATE readers SET newsletter = MAX(newsletter, ask_newsletter AND ?2), hikes = MAX(hikes, ask_hikes AND ?3), ask_newsletter = ask_newsletter AND NOT ?2, ask_hikes = ask_hikes AND NOT ?3, confirmed = ?4, words = ask_words WHERE k = ?1 AND (ask_newsletter AND ?2 OR ask_hikes AND ?3)")
      .bind(k, +yes[1], +yes[2], Date.now())]);
  if (no) {
    const stops = ["newsletter", "hikes"].filter((_, i) => no[i]).map((list) => stopOnLeave(db, list, k));
    const written = await db.batch([
      ...stops,
      db.prepare("DELETE FROM came WHERE (?2 AND k = ?1 || ':newsletter') OR (?3 AND k = ?1 || ':hikes')").bind(k, ...no),
      db.prepare("UPDATE readers SET newsletter = newsletter AND NOT ?2, hikes = hikes AND NOT ?3, ask_newsletter = ask_newsletter AND NOT ?2, ask_hikes = ask_hikes AND NOT ?3 WHERE k = ?1").bind(k, ...no),
      db.prepare("DELETE FROM readers WHERE k = ? AND NOT (newsletter OR hikes OR ask_newsletter OR ask_hikes)").bind(k)]);
    if (written.slice(0, stops.length).some((result) => result.meta.changes)) await stopBroadcasts(env, db, true).catch(() => {});
  }
  const row = await db.prepare("SELECT * FROM readers WHERE k = ?").bind(k).first();   // the page says what is so now
  if (!row) return page("You’re not on our list.", "<p>We keep no address under this link, and we won’t send you news. A place on a hike is kept apart: the link in its own mail cancels it. You are welcome to sign up again at any time.</p>");
  const ask = lists(row, "ask_"), on = lists(row), items = (l) => `<ul>${l.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>`;
  return page(ask.length ? "One press, and you’re on the list." : "You’re on the list.",
    (ask.length ? `<p>You asked for:</p>${items(ask)}${button("/you", k, `join-${row.ask_newsletter}${row.ask_hikes}`, ask.length > 1 ? "Yes, send me both" : "Yes, send it to me")}` : "")
    + (on.length ? `<p>You get:</p>${items(on)}<p>Changed your mind? One press is enough.</p>` : "<p>Not you, or changed your mind? Do nothing, and we send you nothing.</p>")
    + (on.length + ask.length > 1 ? (row.newsletter ? button("/you", k, "leave-newsletter", "Leave the newsletter", "q") : "") + (row.hikes ? button("/you", k, "leave-hikes", "Leave the hiking news", "q") : "") : "")
    + button("/you", k, "leave-both", "Leave, and delete my address from the list", "q"));
}

async function mine(env, k, act) {
  const db = await store(env);
  if (act === "cancel") await db.prepare("DELETE FROM places WHERE k = ?").bind(k).run();
  const row = await db.prepare("SELECT title, starts, party FROM places WHERE k = ?").bind(k).first();
  if (!row) return page("There’s no place under this link.", "<p>It was cancelled, or the hike is over. We keep no name or address for it. News by mail is kept apart: each of those mails has its own link to leave.</p>");
  return page("Your place on the hike", `<p><strong>${esc(row.title)}</strong><br>${esc(when(row.starts))}<br>For ${row.party} ${row.party > 1 ? "people" : "person"}</p>${button("/place", k, "cancel", "I can’t come. Cancel this")}`);
}

// ---- for Hass: who comes to one hike, by first name and group size; and to forget one person. No address ever goes out here.

async function same(a, b) {
  const [x, y] = await Promise.all([a, b].map(print));   // equal length, and where they first differ says nothing about the key
  return x === y;
}

const LISTS = { newsletter: "Michael's newsletter", hikes: "news of the North Coast Hiking Club" };

const THERE = "NOT EXISTS (SELECT 1 FROM came JOIN came AS begun ON came.n > begun.n WHERE came.k = readers.k || ':' || ?1 AND begun.k = ?1 || '/' || ?2)";   // his yes to this list was there when the issue began

async function issue(env, { list, id, subject, text }) {
  // One call sends one batch, and Hass calls again until nobody is left. Twice the same call never sends twice.
  if (!env.RESEND_KEY || await signupMode(env) !== "open") throw new Told(503, "The club service isn't open. Nothing was sent.");
  if (!Object.hasOwn(LISTS, list) || typeof subject !== "string" || !subject.trim() || subject.length > 150 || /[\x00-\x1f\x7f]/.test(subject) || typeof text !== "string" || !text.trim()) throw new Told(400, "An issue needs a list, its date, a subject in one line and a text. Nothing was sent.");
  const now = Date.now(), day = new Date(now).toISOString().slice(0, 10), age = /^\d{4}-\d\d-\d\d$/.test(id) ? (Date.parse(day) - Date.parse(id)) / DAY : NaN;
  if (!(age >= -1 && age <= 14)) throw new Told(400, "An issue goes out within 14 days of its date. Nothing was sent.");
  const db = await store(env), words = await print(JSON.stringify([subject, text]));
  await db.prepare("INSERT INTO issues SELECT ?1, ?2, ?3 WHERE NOT EXISTS (SELECT 1 FROM broadcast_job WHERE list = ?1 AND id = ?2) ON CONFLICT DO NOTHING").bind(list, id, words).run();
  // The same edition as a Broadcast, also a stopped one, ends this way out (broadcast.mjs), a second try included.
  if (await db.prepare("SELECT 1 AS other FROM broadcast_job WHERE list = ? AND id = ?").bind(list, id).first()) throw new Told(409, "This issue belongs to a Broadcast. Nothing was sent now.");
  if ((await db.prepare("SELECT words FROM issues WHERE list = ? AND id = ?").bind(list, id).first()).words !== words) throw new Told(409, "This issue began to go out with other words. Nothing was sent now.");
  // A batch without a clear answer is tried again first, under its own key: Resend sends one key once within 24 hours. So it is tried for 23 hours. An hour later, when a last try
  // is long over, it counts as sent, whoever calls: once is better than twice.
  const last = now - 23 * DAY / 24;
  await db.prepare("UPDATE had SET sure = 1 WHERE at < ?").bind(last - DAY / 24).run();
  let { batch, at = now } = await db.prepare("SELECT batch, at FROM had WHERE list = ? AND id = ? AND NOT sure AND at >= ?").bind(list, id, last).first() || {};
  if (batch) await db.prepare("UPDATE had SET again = 1 WHERE batch = ?").bind(batch).run();
  else {
    batch = newKey();   // the readers are taken and counted in one transaction, before anything goes out: at most 100, as Resend takes them, and none once a newer issue has begun, or while a batch of another one is on its way
    await db.batch([db.prepare(`INSERT INTO had SELECT k, ?1, ?2, ?3, ?4, 0, 0 FROM readers WHERE ${list} AND ${THERE} AND k NOT IN (SELECT k FROM had WHERE list = ?1 AND id = ?2)
      AND NOT EXISTS (SELECT 1 FROM issues WHERE list = ?1 AND id > ?2) AND NOT EXISTS (SELECT 1 FROM had WHERE list = ?1 AND id <> ?2 AND NOT sure) LIMIT MAX(0, MIN(100, ?5 - COALESCE((SELECT n FROM mails WHERE day = ?6 AND who = 'all'), 0))) ON CONFLICT(k, list) DO UPDATE SET id = ?2, batch = ?3, at = ?4, again = 0, sure = 0`).bind(list, id, batch, now, MAILS.news, day),
    db.prepare("INSERT INTO mails SELECT ?1, 'all', (SELECT COUNT(*) FROM had WHERE batch = ?2) WHERE true ON CONFLICT DO UPDATE SET n = n + excluded.n").bind(day, batch),
    db.prepare("INSERT INTO came (k) SELECT ?1 || '/' || ?2 WHERE EXISTS (SELECT 1 FROM had WHERE batch = ?3) ON CONFLICT DO NOTHING").bind(list, id, batch)]);
  }
  const { results: to } = await db.prepare(`SELECT email, readers.k FROM had JOIN readers ON readers.k = had.k WHERE batch = ? AND ${list} ORDER BY readers.k`).bind(batch).all();
  let stopped = null;
  if (to.length) {
    let got = null, said = null;
    try {
      if (Date.now() >= at + 23 * DAY / 24) throw new Error("too late");   // the last look before it goes out, however long the steps above took
      got = await fetch("https://api.resend.com/emails/batch", {
        method: "POST", signal: AbortSignal.timeout(20000), headers: { authorization: `Bearer ${env.RESEND_KEY}`, "content-type": "application/json", "idempotency-key": "issue/" + batch },
        body: JSON.stringify(to.map(({ email, k }) => {
          const leave = `${env.HOME}/you?k=${k}`;
          return { from: FROM, reply_to: "hello@avoshack.com", to: [email], subject, headers: { "List-Unsubscribe": `<${leave}&do=leave-${list}>`, "List-Unsubscribe-Post": "List-Unsubscribe=One-Click" },
            text: [text.trim(), "", "--", `You get this because you said yes to ${LISTS[list]}. To leave, open this link and press the button:`, leave, "", SHOP].join("\n") };
        })),
      });
      said = await got.json();
    } catch { /* no clear answer: the batch stays open */ }
    // The same key with other words means that the first try went out, and somebody has left since.
    if ((got?.ok && Array.isArray(said?.data)) || said?.name === "invalid_idempotent_request") await db.prepare("UPDATE had SET sure = 1 WHERE batch = ?").bind(batch).run();
    else {
      stopped = typeof said?.name === "string" ? said.name.slice(0, 60) : "no clear answer";
      if (got && got.status >= 400 && got.status < 500 && got.status !== 409) await db.batch([   // a clear no to the only try: nothing went out, so these readers are free again. After a second try it proves nothing about the first
        db.prepare("UPDATE mails SET n = n - (SELECT COUNT(*) FROM had WHERE batch = ?1 AND NOT again) WHERE who = 'all' AND day = (SELECT date(MAX(at) / 1000, 'unixepoch') FROM had WHERE batch = ?1)").bind(batch),
        db.prepare("DELETE FROM had WHERE batch = ? AND NOT again").bind(batch)]);
    }
  } else {
    await db.prepare("UPDATE had SET sure = 1 WHERE batch = ?").bind(batch).run();   // all of them left before it was tried again
    if (await db.prepare("SELECT 1 AS newer FROM issues WHERE list = ? AND id > ?").bind(list, id).first()) throw new Told(409, "A newer issue has begun to go out. Nothing was sent now.");
    if (await db.prepare("SELECT 1 AS other FROM had WHERE list = ? AND id <> ? AND NOT sure").bind(list, id).first()) stopped = "an earlier issue is still going out";
  }
  const n = await db.prepare(`SELECT COUNT(CASE WHEN sure THEN 1 END) AS sent, COUNT(CASE WHEN NOT sure THEN 1 END) AS unsure, COUNT(CASE WHEN sure IS NULL THEN 1 END) AS waiting
    FROM readers LEFT JOIN had ON had.k = readers.k AND had.list = ?1 AND had.id = ?2 WHERE ${list} AND ${THERE}`).bind(list, id).first();
  return json({ ...n, stopped });
}

async function hass(request, env, url) {
  if ((env.HASS_KEY || "").length < 32 || !await same(request.headers.get("authorization") || "", `Bearer ${env.HASS_KEY}`)) return json({ error: "Not found." }, 404);
  const db = await store(env);
  if (url.pathname === "/hass/who" && request.method === "GET") {
    const { results } = await db.prepare("SELECT name, party FROM places WHERE hike = ? ORDER BY at").bind(url.searchParams.get("hike") || "").all();
    // Letters only: a name is typed by a stranger and is read by a program and by Mike.
    return json({ people: results.map((r) => ({ first: r.name.split(/\s+/)[0].replace(/[^\p{L}\p{M}'’-]/gu, "").slice(0, 40) || "Guest", party: r.party })), seats: results.reduce((n, r) => n + r.party, 0) });
  }
  if (url.pathname === "/hass/issue" && request.method === "POST") return await issue(env, await form(request, 8 * MOST));
  if (url.pathname === "/hass/broadcast" && request.method === "POST") {
    const result = await broadcast(env, db, await form(request, 8 * MOST), await signupMode(env) === "open");
    return json(result, result.state === "invalid" ? 409 : 200);
  }
  if (url.pathname === "/hass/forget" && request.method === "POST") {
    const who = address((await form(request)).email);
    const person = await db.prepare("SELECT k FROM readers WHERE email = ?").bind(who).first();
    const gone = await db.batch([
      ...["newsletter", "hikes"].map((list) => stopOnLeave(db, list, person?.k ?? "")),
      ...[["readers", "email", who], ["places", "email", who], ["mails", "who", await print(who)]].map(([t, c, v]) => db.prepare(`DELETE FROM ${t} WHERE ${c} = ?`).bind(v)),
    ]);
    if (gone[0].meta.changes || gone[1].meta.changes) await stopBroadcasts(env, db, true).catch(() => {});
    return json({ lists: gone[2].meta.changes, places: gone[3].meta.changes });
  }
  return json({ error: "Not found." }, 404);
}

function network(ip) {
  // An IPv6 visitor can change the last half of his address at will, so he counts by the first half, written out: 2001:db8::1 is 2001:db8:0:0.
  if (!ip.includes(":")) return ip;
  const [a, b] = ip.split("::").map((s) => (s ? s.split(":") : []));
  return (b ? [...a, ...Array(Math.max(0, 8 - a.length - b.length)).fill("0"), ...b] : a).slice(0, 4).map((g) => parseInt(g, 16)).join(":");
}

// ---- the test address, before the forms open

const field = (name, type, words) => `<label>${words}<input name="${name}" type="${type}" ${type === "checkbox" ? "" : "required"}></label>`;
const TEST = `<p class="test">TEST. This is not the shop’s website. Use only your own address.</p>
<form data-to="/api/subscriptions"><h2>News</h2>${field("email", "email", "Your email address")}${field("newsletter", "checkbox", "Michael’s newsletter ")}${field("hikes", "checkbox", "Hiking club news ")}<input class="hp" name="website" tabindex="-1" autocomplete="off" aria-hidden="true"><button>Sign me up</button><p role="status"></p></form>
<form data-to="/api/rsvps"><h2>Test hike, 3 places</h2>${field("name", "text", "Your name")}${field("email", "email", "Your email address")}${field("partySize", "number", "How many people")}<button>Save my place</button><p role="status"></p></form>`;
const TEST_JS = `for (const f of document.querySelectorAll("form")) f.onsubmit = async (e) => { e.preventDefault(); const d = Object.fromEntries(new FormData(f)), out = f.querySelector("[role=status]");
  for (const c of f.querySelectorAll("[type=checkbox]")) d[c.name] = c.checked; if (d.partySize) { d.partySize = Number(d.partySize); d.eventId = "test-hike"; } out.textContent = "One moment…";
  try { const r = await (await fetch(f.dataset.to, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(d) })).json(); out.textContent = r.message || r.error; } catch { out.textContent = "No answer. Please try again."; } };`;

async function answer(request, env, url, test, ours) {
  const path = url.pathname, sends = request.method === "POST", home = test ? url.origin : env.HOME;
  try {
    if (url.protocol !== "https:" || !test && url.origin !== env.HOME) return json({ error: "Not found." }, 404);
    if (test && path.startsWith("/hass/")) return json({ error: "Not found." }, 404);
    if (path.startsWith("/hass/")) return await hass(request, env, url);
    if (!sends && request.method !== "GET") return json({ error: "Not allowed." }, 405);
    if (path === "/you" || path === "/place") return await (path === "/you" ? you : mine)(env, url.searchParams.get("k") || "", sends ? url.searchParams.get("do") || "" : "");
    const mode = await signupMode(env);
    if (test && mode !== "test") return json({ error: "Not found." }, 404);
    const open = !!env.RESEND_KEY && (test || mode === "open");
    if (!sends) {
      if (path === "/api") return await state(env, open, test);
      if (test && path === "/") return page("Sign-up test", TEST, 200, '<script src="/test.js"></script>');
      if (test && path === "/test.js") return new Response(TEST_JS, { headers: { ...SAFE, "content-type": "text/javascript; charset=utf-8" } });
    } else if (path === "/api/subscriptions" || path === "/api/rsvps") {
      if (!ours) throw new Told(403, "Please use the form on the page.");
      if (!open) throw new Told(503, NOT_OPEN);
      // By the address Cloudflare saw. Used for this count only, not kept. When it can't count, he may go on.
      if (!(await env.FORMS.limit({ key: network(request.headers.get("cf-connecting-ip") || "") }).catch(() => ({ success: true }))).success) throw new Told(429, "That was a lot at once. Please wait a minute.");
      const data = await form(request);
      if (data.website) throw new Told(400, "Please use the form on the page.");   // a field no person sees
      return await (path === "/api/rsvps" ? place : join)(env, data, home, test);
    }
    return json({ error: "Not found." }, 404);
  } catch (e) {
    if (e instanceof Told) return json({ error: e.message }, e.status);
    return path.startsWith("/api") || path.startsWith("/hass/") ? json({ error: NOT_SURE }, 503) : page("Please try again.", `<p>${NOT_SURE}</p>`, 503);
  }
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url), test = url.hostname.endsWith(".workers.dev"), api = url.pathname.startsWith("/api"), from = request.headers.get("origin");
    const shop = env.SHOPS.includes(from), asks = api && shop && request.method === "OPTIONS";   // a browser asks first, before it sends a form to another name
    const got = asks ? new Response(null, { status: 204, headers: SAFE }) : await answer(request, env, url, test, shop || (test && from === url.origin));
    if (api) got.headers.set("vary", "origin");
    // Only the shop's own pages may read an answer from another name. The links in our mails need none of this.
    if (api && shop) for (const [what, value] of [["origin", from], ["methods", "GET, POST"], ["headers", "content-type"]]) got.headers.set("access-control-allow-" + what, value);
    return got;
  },

  // Once a night: what we said we would delete.
  async scheduled(event, env) {
    const db = await store(env), now = Date.now();
    if (event.cron === "* * * * *") return stopBroadcasts(env, db, await signupMode(env) === "open");
    await db.batch([
      db.prepare("DELETE FROM readers WHERE NOT newsletter AND NOT hikes AND asked < ?").bind(now - KEEP.asked * DAY),
      db.prepare("UPDATE readers SET ask_newsletter = 0, ask_hikes = 0 WHERE asked < ?").bind(now - KEEP.asked * DAY),
      db.prepare("DELETE FROM had WHERE k NOT IN (SELECT k FROM readers)"),
      db.prepare("DELETE FROM came WHERE k LIKE '%:%' AND substr(k, 1, instr(k, ':') - 1) NOT IN (SELECT k FROM readers)"),
      db.prepare("DELETE FROM broadcast_consent WHERE consent NOT IN (SELECT n FROM came)"),
      db.prepare("DELETE FROM mails WHERE day <= ?").bind(new Date(now - 7 * DAY).toISOString().slice(0, 10))]);
    // First the hikes' own days: one that was moved must not lose its guests. Without the list the day we last read counts: 14 days are 14 days.
    let events = [], failed = null;
    try { ({ events } = await club(env, false)); } catch (e) { failed = e; }
    await db.batch([...events.filter((e) => starts(e)).map((e) => db.prepare("UPDATE places SET starts = ?, title = ? WHERE hike = ?").bind(starts(e), String(e.title), e.id)),
      db.prepare("DELETE FROM places WHERE starts < ?").bind(now - KEEP.hike * DAY)]);
    if (failed) throw failed;   // Cloudflare shows a night without the list as failed
  },
};
