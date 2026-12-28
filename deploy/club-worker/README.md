# The club service: newsletter, hike news, hike places

One small Cloudflare Worker at `avoshack.com/club/*` with one D1 database (AGE-10269). The shop's pages stay static files.
It replaces the local [community-server.py](../../storefront-mockup/community-server.py) on the public site and keeps its rules.
**The forms are closed** until `OPEN` in [wrangler.jsonc](wrangler.jsonc) says `"yes"`.

| Address | What it does |
| --- | --- |
| `GET /club/api` | The hikes from the published `community.json`, with the places left. No names |
| `POST /club/api/subscriptions` | Notes what somebody asked for and sends one mail with a link. Nobody is on a list yet |
| `POST /club/api/rsvps` | Saves the place at once, if there is room, and sends a mail with a link to cancel |
| `/club/you?k=...` | The link in a news mail: say yes, leave one list, or leave and be deleted. Only a button changes anything |
| `/club/place?k=...` | The link in a hike mail: see the place, cancel it |
| `GET /club/hass/who?hike=ID` | For Hass, with its key: first names and group sizes of one hike. Never an address |
| `POST /club/hass/forget` | For Hass, with its key: deletes one person everywhere |
| `/club/` | Only on the `workers.dev` address: a test page with its own made-up hike |

## What is kept

| What | Why | How long |
| --- | --- | --- |
| Address and chosen lists | To send what was asked for | Until the person leaves. If never confirmed, 7 days |
| Name, address and group size for a hike | To keep the place and know who comes | 14 days after the hike |
| Address and a number | At most three of our mails to one address a day | Two days |

Nobody's network address is stored, and nothing typed is logged or put in a mail. Mail goes out through Resend, which sees the address and the text.

**Backup:** D1's Time Travel can put the whole database back to any minute of the last 7 days (free plan). After a restore, people who left since then are on the list again: write no news before that is put right.
**Forget one person by hand** (Cloudflare, D1, `avoshack-club`, Console), with the address in small letters, one line at a time:

```sql
DELETE FROM readers WHERE email = '...';
DELETE FROM places WHERE email = '...';
DELETE FROM mails WHERE who = '...';
```

## Deploying

Graham connects this folder once (Workers & Pages, root directory `deploy/club-worker`, deploy command `npx wrangler@4.177.0 deploy`, only `main`). From then on a merge deploys it.
The first deploy makes the database. `RESEND_KEY` (may only send, only for avoshack.com) and `HASS_KEY` (40 random characters) are secrets that he types in the dashboard.

**Undo:** revert the merge, or in the dashboard take off the route. The pages then say that sign-up isn't open. The data stays.

**Opening**, in one change, after a real entry went all the way at the test address: `"OPEN": "yes"`, `"workers_dev": false`, `HIKES` at avoshack.com, the marker in the pages, and the privacy words.

## Known limits

- At most 95 mails a day in all (Resend's free plan stops at 100). After that the news form says that it can't send, and a place is saved without a mail.
- A place needs no confirmed address, so that it is certain at once. Somebody could take places with made-up addresses; the limit is ten forms a minute from one visitor.
- When Mike cancels or moves a hike, nobody is written to by itself.

Tests: `python3 -B -m unittest hass.tests.test_club_worker` (needs node 22, no network).
