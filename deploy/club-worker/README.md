# The club service: newsletter, hike news, hike places

One small Cloudflare Worker at `club.avoshack.com` with one D1 database (AGE-10269), in the Cloudflare account that holds avoshack.com.
The shop's pages stay static files in another account, at `www.avoshack.com`; only they (and the old name, until it goes) may use the forms.
It replaces the local [community-server.py](../../storefront-mockup/community-server.py) on the public site and keeps its rules.
**The forms are open** while `OPEN` in [wrangler.jsonc](wrangler.jsonc) says `"yes"`. The pages show them while the website's release source has `hass/templates/home/club.json`.

| Address | What it does |
| --- | --- |
| `GET /api` | The hikes from the published `community.json`, with the places left. No names |
| `POST /api/subscriptions` | Notes what somebody asked for and sends one mail with a link. Nobody is on a list yet |
| `POST /api/rsvps` | Saves the place at once, if there is room, and sends a mail with a link to cancel |
| `/you?k=...` | The link in a news mail: say yes, leave one list, or leave and be deleted from the list. Only a button changes anything |
| `/place?k=...` | The link in a hike mail: see the place, cancel it |
| `GET /hass/who?hike=ID` | For Hass, with its key: first names and group sizes of one hike. Never an address |
| `POST /hass/forget` | For Hass, with its key: deletes one person everywhere |
| `/` | Only on the `workers.dev` address: a test page with its own made-up hike |

## What is kept

| What | Why | How long |
| --- | --- | --- |
| Address and chosen lists | To send what was asked for | Until the person leaves. If never confirmed, 7 days |
| Name, address and group size for a hike | To keep the place and know who comes | 14 days after the hike. If the list of hikes can't be read, after the day we last read for it |
| A fingerprint (SHA-256) of the address and a number | At most three of our mails a day and six a week to one address | Seven days |

Nobody's network address is stored, and nothing typed is logged or put in a mail. Mail goes out through Resend, which sees the address and the text.

**Backup:** D1's Time Travel can put the whole database back to any minute of the last 7 days (free plan). After a restore, people who left since then are on the list again: write no news before that is put right.
**Forget one person by hand** (Cloudflare, D1, `avoshack-club`, Console), with the address in small letters, one line at a time:

```sql
DELETE FROM readers WHERE email = '...';
DELETE FROM places WHERE email = '...';
```

By hand the fingerprint stays, for seven days at most. `POST /hass/forget` deletes that too.

## Deploying

By Graham, on his own computer, signed in to the account that holds avoshack.com. GitHub is not connected to that account, on purpose. From the reviewed commit:

```sh
cd deploy/club-worker
npx wrangler@4.177.0 login && npx wrangler@4.177.0 whoami
CLOUDFLARE_ACCOUNT_ID=... npx wrangler@4.177.0 deploy
npx wrangler@4.177.0 logout
```

The first deploy makes the database and the DNS name; later ones find them by name. `RESEND_KEY` (may only send, only for avoshack.com) and `HASS_KEY` (40 random characters) are secrets that he types in the dashboard himself.

**Undo:** in the dashboard, Deployments, Rollback; or take off the domain `club.avoshack.com`. The pages then say that sign-up isn't open. The data stays.

**Opening:** first this service, then the pages. Deploy, check that `/api` says `"acceptsSubmissions":true` (it does so only with `RESEND_KEY`; whether Resend takes the key, only a real entry shows) and that the `workers.dev` address is gone, and only then publish the website with `club.json`.

**Closing:** the other way round, first the pages. In a hurry the service alone: `"OPEN": "no"` and deploy. The forms then say that sign-up isn't open; links in mails that are out still work.

## Known limits

- At most 95 mails a day in all (Resend's free plan stops at 100), and 20 before the opening. After that the news form says that it can't send, and a place is saved without a mail.
- A place needs no confirmed address, so that it is certain at once. Somebody could take places with made-up addresses; the limit is ten forms a minute from one visitor.
- An address that had its three or six mails gets no more, a confirmation or a cancel link included, and the page can't say so: it would tell a stranger that we know
  the address. An empty mail goes to Resend's own test address instead, so that the answer is the same, and it counts in the day's 95.
- The answer to a sign-up never says whether we know the address. But the places left are public: somebody who signs up a stranger's address for a hike and sees
  the number stay the same knows that this person had a place already. That person gets a mail about it, within the limits above. So the number of guests is not published.
- When Mike cancels or moves a hike, nobody is written to by itself.

Tests: `python3 -B -m unittest hass.tests.test_club_worker` (needs node 22, no network).
