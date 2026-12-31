// The club database owns consent. Resend gets only the recipients of an approved edition.
const LISTS = new Map([["newsletter", "Avocado Shack newsletter"], ["hikes", "Avocado Shack hiking updates"]]);
const FROM = "Avocado Shack <hello@avoshack.com>", REPLY = "hello@avoshack.com";
const LEAVE = "{{{RESEND_UNSUBSCRIBE_URL}}}", SHOP = "Avocado Shack, 2190 Main Street, Morro Bay, CA 93442";
const ACTIVE = "state IN ('preparing', 'arming', 'scheduled')";
const TEN_MINUTES = 600000, LOCK = 25000, CONTACT_CAP = 1000;
const ID = /^[a-z0-9-]{1,80}$/i;

export const BROADCAST_TABLES = [
  "CREATE TABLE IF NOT EXISTS broadcast_segment (list TEXT PRIMARY KEY, remote TEXT NOT NULL)",
  "CREATE TABLE IF NOT EXISTS broadcast_consent (list TEXT NOT NULL, consent INTEGER NOT NULL, PRIMARY KEY(list, consent))",
  "CREATE TABLE IF NOT EXISTS broadcast_job (list TEXT NOT NULL, id TEXT NOT NULL, words TEXT NOT NULL, state TEXT NOT NULL, remote TEXT, lease INTEGER NOT NULL DEFAULT 0, asked INTEGER NOT NULL DEFAULT 0, stop INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(list, id))",
  `CREATE UNIQUE INDEX IF NOT EXISTS broadcast_one ON broadcast_job(list) WHERE ${ACTIVE}`,
];

class ProviderError extends Error {
  constructor(status) { super("Resend did not confirm the request"); this.status = status; }
}

function resend(env, until) {
  let next = 0;
  return async (path, method = "GET", data, ignoreMissing = false) => {
    const wait = next - performance.now();
    if (wait > 0) await new Promise((ready) => setTimeout(ready, wait));
    const remaining = Math.min(4500, until - Date.now());
    if (remaining <= 0) throw new ProviderError(0);
    next = performance.now() + 140;  // leave room below Resend's team-wide 10 requests/second
    const response = await fetch(`https://api.resend.com${path}`, {
      method, redirect: "error", signal: AbortSignal.timeout(remaining),
      headers: { authorization: `Bearer ${env.RESEND_KEY}`, "content-type": "application/json" },
      body: data === undefined ? undefined : JSON.stringify(data),
    });
    if (ignoreMissing && response.status === 404) return null;
    if (!response.ok) throw new ProviderError(response.status);
    return await response.json();
  };
}

function providerId(value) {
  if (typeof value !== "string" || !ID.test(value)) throw new ProviderError(0);
  return value;
}

async function all(api, path) {
  const results = [], cursors = new Set();
  let after = "";
  for (let page = 0; page <= CONTACT_CAP / 100; page++) {
    const answer = await api(`${path}?limit=100${after ? `&after=${after}` : ""}`);
    if (!Array.isArray(answer.data) || typeof answer.has_more !== "boolean") throw new ProviderError(0);
    results.push(...answer.data);
    if (!answer.has_more) return results;
    after = providerId(answer.data.at(-1)?.id);
    if (cursors.has(after)) throw new ProviderError(0);
    cursors.add(after);
  }
  throw new ProviderError(0);
}

async function segment(db, api, list) {
  const saved = await db.prepare("SELECT remote FROM broadcast_segment WHERE list = ?").bind(list).first();
  if (saved) return providerId(saved.remote);
  const name = LISTS.get(list);
  const found = (await all(api, "/segments")).filter((entry) => entry.name === name);
  if (found.length > 1) throw new ProviderError(0);
  const remote = providerId((found[0] ?? await api("/segments", "POST", { name })).id);
  await db.prepare("INSERT INTO broadcast_segment VALUES (?, ?)").bind(list, remote).run();
  return remote;
}

// The signup/leave routes add to the same chronological table as older club issues.
function included(db, {list, id}) {
  return db.prepare(`SELECT readers.k, readers.email, came.n FROM readers JOIN came ON came.k = readers.k || ':' || ?1
    JOIN came AS edition ON edition.k = ?1 || '@' || ?2 WHERE readers.${list} AND readers.confirmed IS NOT NULL
    AND came.n < edition.n ORDER BY came.n`).bind(list, id).all();
}

function contacts(entries) {
  const people = new Map();
  for (const person of entries) {
    if (typeof person.email !== "string" || typeof person.unsubscribed !== "boolean") throw new ProviderError(0);
    const email = person.email.toLowerCase();
    if (people.has(email)) throw new ProviderError(0);
    people.set(email, {...person, id: providerId(person.id)});
  }
  return people;
}

function dropConsent(db, list, key, both) {
  const sides = both ? [...LISTS.keys()] : [list];
  return [
    ...sides.flatMap((side) => [
      db.prepare("DELETE FROM came WHERE k = ? || ':' || ?").bind(key, side),
      db.prepare(`UPDATE readers SET ${side} = 0, ask_${side} = 0 WHERE k = ?`).bind(key),
    ]),
    db.prepare("DELETE FROM readers WHERE k = ? AND NOT (newsletter OR hikes OR ask_newsletter OR ask_hikes)").bind(key),
  ];
}

async function audience(db, api, row) {
  const {list} = row;
  if (Date.now() < row.asked + TEN_MINUTES) return {state: "preparing"};  // an add had no clear answer: such a reader may be lost, so not one more with each try
  const {results: eligible} = await included(db, row);
  const knownSegment = await db.prepare("SELECT remote FROM broadcast_segment WHERE list = ?").bind(list).first();
  if (!eligible.length && !knownSegment) return {state: "empty"};
  if (eligible.length > CONTACT_CAP) return {state: "limit"};
  const target = await segment(db, api, list);
  const people = contacts(await all(api, "/contacts"));
  const members = contacts(await all(api, `/segments/${target}/contacts`));
  const {results: seen} = await db.prepare("SELECT consent FROM broadcast_consent WHERE list = ?").bind(list).all();
  const synced = new Set(seen.map((row) => row.consent));
  const wanted = new Map(), optedOutLocally = [];
  for (const reader of eligible) {
    const optedOut = people.get(reader.email)?.unsubscribed === true;
    if (optedOut || (synced.has(reader.n) && !members.has(reader.email))) {
      optedOutLocally.push(...dropConsent(db, list, reader.k, optedOut));
    } else wanted.set(reader.email, reader);
  }
  if (optedOutLocally.length) await db.batch(optedOutLocally);
  const remove = [...members].filter(([email]) => !wanted.has(email));
  const add = [...wanted].filter(([email]) => !members.has(email));
  if (people.size + add.filter(([email]) => !people.has(email)).length > CONTACT_CAP) return {state: "limit"};
  // Small batches leave room for confirmation mails on the shared provider rate limit.
  const changes = [...remove.map(([email, member]) => ({email, member})), ...add.map(([email]) => ({email}))];
  for (const {email, member} of changes.slice(0, 4)) {
    if (member) {
      await api(`/contacts/${member.id}/segments/${target}`, "DELETE", undefined, true);
      continue;
    }
    // Noted before the provider can know this yes: from here on, a reader missing there has left there, and is never added back.
    const {n} = wanted.get(email);
    await db.prepare("INSERT OR IGNORE INTO broadcast_consent VALUES (?, ?)").bind(list, n).run();
    try {
      if (people.has(email)) await api(`/contacts/${people.get(email).id}/segments/${target}`, "POST");
      else await api("/contacts", "POST", { email, segments: [{id: target}] });
    } catch (error) {
      // Only not sent or a clear no takes the note back. Without a clear answer it stays, whatever a readback would show: she may have been added and have left already.
      const refused = error instanceof ProviderError && error.status < 500 && ![408, 409].includes(error.status);
      await (refused ? db.prepare("DELETE FROM broadcast_consent WHERE list = ? AND consent = ?").bind(list, n)
        : db.prepare("UPDATE broadcast_job SET asked = ? WHERE list = ? AND id = ? AND lease = ?").bind(Date.now(), list, row.id, row.lease)).run();
      throw error;
    }
  }
  if (changes.length) return {state: "preparing"};  // read back membership on the next call, including lost responses
  if (!wanted.size) return {state: "empty"};
  const consents = [...wanted.values()].map(({n}) => n);
  await db.prepare("INSERT OR IGNORE INTO broadcast_consent SELECT ?, value FROM json_each(?)").bind(list, JSON.stringify(consents)).run();
  return {target, consents};
}

function lookup(db, {list, id}) {
  return db.prepare("SELECT * FROM broadcast_job WHERE list = ? AND id = ?").bind(list, id).first();
}

function state(db, row, value) {
  return db.prepare("UPDATE broadcast_job SET state = ? WHERE list = ? AND id = ? AND lease = ?")
    .bind(value, row.list, row.id, row.lease).run();
}

export function stopOnLeave(db, list, key) {
  // Cancel rather than assume a provider will recompute the audience of an already scheduled Broadcast.
  return db.prepare(`UPDATE broadcast_job SET stop = 1 WHERE list = ? AND ${ACTIVE}
    AND EXISTS (SELECT 1 FROM readers WHERE k = ? AND ${list})`).bind(list, key);
}

async function observe(api, row) {
  const path = `/broadcasts/${providerId(row.remote)}`;
  const info = await api(path);
  if (info.id !== row.remote) throw new ProviderError(0);
  if (info.status === "sent") return "sent";
  if (info.status === "canceled") return "partly_sent";
  if (info.status === "scheduled" || info.status === "queued") {
    if (!row.stop) return "scheduled";
    await api(`${path}/cancel`, "POST");
    const canceled = await api(path);
    if (canceled.id !== row.remote) throw new ProviderError(0);
    if (canceled.status === "draft") return "stopped";
    if (canceled.status === "canceled") return "partly_sent";
    if (canceled.status === "sent") return "sent";
    return "arming";
  }
  if (info.status === "draft" && row.state === "preparing" && row.stop) return "stopped";
  if (info.status === "draft" && Date.now() < row.asked + 120000) return "arming";
  if (info.status === "draft" && row.state === "scheduled" && row.stop) return "stopped";
  return "check_resend";
}

async function processJob(env, db, snapshot, data) {
  const seconds = Date.now(), lease = seconds + LOCK;
  const row = await db.prepare(`UPDATE broadcast_job SET lease = ?1 WHERE list = ?2 AND id = ?3 AND lease < ?4 AND ${ACTIVE} RETURNING *`)
    .bind(lease, snapshot.list, snapshot.id, seconds).first();
  if (!row) return (await lookup(db, snapshot)).state;
  const api = resend(env, lease - 5000);
  try {
    let next;
    if (row.remote && (row.state !== "preparing" || row.stop)) {
      next = await observe(api, row);
    } else if (row.stop) {
      next = "stopped";
    } else {
      const {target, consents, state: sync} = await audience(db, api, row);
      if (sync) next = sync;
      else {
        const draft = row.remote ?? providerId((await api("/broadcasts", "POST", { ...data, segment_id: target, send: false,
          name: `${LISTS.get(row.list)} ${row.id}`, from: FROM, reply_to: REPLY })).id);
        // Persist the remote draft before asking to send it. Once arming begins we only read or cancel that draft.
        await db.prepare("UPDATE broadcast_job SET remote = ? WHERE list = ? AND id = ? AND lease = ?")
          .bind(draft, row.list, row.id, lease).run();
        const {results} = await included(db, row);
        if (JSON.stringify(results.map(({n}) => n)) !== JSON.stringify(consents)) return "preparing";
        const armed = await db.prepare("UPDATE broadcast_job SET state = 'arming', asked = ?1 WHERE list = ?2 AND id = ?3 AND lease = ?4 AND NOT stop AND ?1 < lease - 5000")
          .bind(Date.now(), row.list, row.id, lease).run();
        if (!armed.meta.changes) return "preparing";
        await api(`/broadcasts/${draft}/send`, "POST", {scheduled_at: new Date(Date.now() + TEN_MINUTES).toISOString()});
        next = "scheduled";
      }
    }
    await state(db, row, next);
    return next;
  } catch (error) {
    const current = await lookup(db, row);
    if (error instanceof ProviderError) {
      if ([401, 403].includes(error.status) && !current.remote) {
        await state(db, row, "closed");
        return "closed";
      }
      if ([400, 422].includes(error.status) && !current.stop && current.state !== "scheduled") {
        await state(db, row, "check_resend");
        return "check_resend";
      }
    }
    return current.state;
  } finally {
    await db.prepare("UPDATE broadcast_job SET lease = 0 WHERE list = ? AND id = ? AND lease = ?").bind(row.list, row.id, lease).run();
  }
}

export async function broadcast(env, db, body, open) {
  const {list, id, action, subject, html, text} = body;
  const day = Date.parse(id);
  if (!LISTS.has(list) || typeof id !== "string" || !Number.isFinite(day) || new Date(day).toISOString().slice(0, 10) !== id
      || !["prepare", "stop"].includes(action)) return {state: "invalid"};
  if (action === "stop") {
    await db.batch([db.prepare("INSERT OR IGNORE INTO broadcast_job(list, id, words, state, stop) VALUES (?, ?, '', 'stopped', 1)").bind(list, id),
      db.prepare("UPDATE broadcast_job SET stop = 1 WHERE list = ? AND id = ?").bind(list, id)]);
  } else {
    if (!open || !env.RESEND_KEY) {
      const started = await lookup(db, body);
      if (!started || !started.remote) return {state: "closed"};
      return broadcast(env, db, {...body, action: "stop"}, open);
    }
    const days = (Date.now() - day) / 86400000;
    if (!(days >= -1 && days <= 14) || typeof subject !== "string" || !subject.trim() || subject.length > 150
        || /[\x00-\x1f\x7f]/.test(subject) || typeof html !== "string" || !html.includes(LEAVE) || !html.includes(SHOP)
        || typeof text !== "string" || !text.includes(LEAVE) || !text.includes(SHOP)) return {state: "invalid"};
    const bytes = new TextEncoder().encode(JSON.stringify([subject, html, text]));
    const digest = Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", bytes)), (b) => b.toString(16).padStart(2, "0")).join("");
    // One edition has one way out. /hass/issue claims it in `issues`, this one in `broadcast_job`, each in the statement that looks for the other.
    await db.batch([db.prepare("INSERT OR IGNORE INTO broadcast_job(list, id, words, state) SELECT ?1, ?2, ?3, 'preparing' WHERE NOT EXISTS (SELECT 1 FROM issues WHERE list = ?1 AND id = ?2)").bind(list, id, digest),
      db.prepare("INSERT OR IGNORE INTO came(k) SELECT ?1 || '@' || ?2 WHERE EXISTS (SELECT 1 FROM broadcast_job WHERE list=?1 AND id=?2 AND NOT stop)").bind(list, id)]);
    const row = await lookup(db, body);
    if (!row) {
      const older = await db.prepare("SELECT 1 AS begun FROM issues WHERE list = ? AND id = ?").bind(list, id).first();
      return {state: older ? "invalid" : "preparing"};  // begun by /hass/issue, or the previous letter is still active
    }
    if (!row.stop && row.words !== digest) return {state: "invalid"};
  }
  const row = await lookup(db, body);
  if (!env.RESEND_KEY) return {state: row.remote ? "check_resend" : "stopped"};
  const result = await processJob(env, db, row, {subject, html, text});
  return {state: result === "arming" ? "preparing" : result};
}

export async function stopBroadcasts(env, db, open) {
  if (!env.RESEND_KEY) return;
  if (!open) await db.prepare(`UPDATE broadcast_job SET stop = 1 WHERE ${ACTIVE}`).run();
  const {results} = await db.prepare(`SELECT * FROM broadcast_job WHERE stop AND ${ACTIVE}`).all();
  for (const row of results) await processJob(env, db, row, null);
}
