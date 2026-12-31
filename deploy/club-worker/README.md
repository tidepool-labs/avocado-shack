# The club service: newsletter, hike news, hike places

One small Cloudflare Worker at `club.avoshack.com` with one D1 database (AGE-10269), in the Cloudflare account that holds avoshack.com.
The shop's pages stay static files in another account, at `www.avoshack.com`; only they (and the old name, until it goes) may use the forms.
It replaces the local [community-server.py](../../storefront-mockup/community-server.py) on the public site and keeps its rules.
Public forms start closed. The one-row `club_settings` table in D1 controls whether the Worker accepts them.

| Address | What it does |
| --- | --- |
| `GET /api` | The hikes from the published `community.json`, with the places left. No names |
| `POST /api/subscriptions` | Notes what somebody asked for and sends one mail with a link. Nobody is on a list yet |
| `POST /api/rsvps` | Saves the place at once, if there is room, and sends a mail with a link to cancel |
| `/you?k=...` | The link in a news mail: say yes, leave one list, or leave and be deleted from the list. Only a button changes anything |
| `/place?k=...` | The link in a hike mail: see the place, cancel it |
| `GET /hass/who?hike=ID` | For Hass, with its key: first names and group sizes of one hike. Never an address |
| `POST /hass/broadcast` | For Hass, with its key, after Mike's yes. Provide `list` (`newsletter` or `hikes`), edition date `id`, `action` (`prepare` or `stop`), and the approved `subject`, `text` and `html`. Returns state only. |
| `POST /hass/issue` | The older Hass batch protocol. The Worker lets one edition out by one of the two ways only. Keep the old `club.letters` setting off when using Broadcasts. |
| `POST /hass/forget` | For Hass, with its key: deletes one person everywhere |
| `/` | Only on the `workers.dev` address: a test page with its own made-up hike |

## What is kept

| What | Why | How long |
| --- | --- | --- |
| Address and chosen lists | To send what was asked for | Until the person leaves. If never confirmed, 7 days |
| Which issue a reader had last, and a running number of the yes to each list | So that no issue comes twice | Until the person leaves |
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

## Sending an issue

New mailings use Resend Broadcasts. The Worker reconciles an approved edition's list against its dedicated Resend segment before scheduling. Only readers confirmed for that list before it began are eligible. A local leave that reaches the Worker during preparation or the hold window stops the edition. A Resend unsubscribe is brought back to the club list before the next edition. That a reader is handed to Resend is noted before it is done, so one who has left there meanwhile is not added back. If Resend gives no clear answer, or the Worker is cut off at that moment, a reader who never arrived there counts as gone too: he leaves the list and can sign up again. After an unclear answer the edition waits ten minutes, so an outage costs one reader in ten minutes at most, not one with each try. Resend provides the mailbox unsubscribe header and substitutes its unsubscribe link in the letter. The provider can also keep suppression and delivery records.

Hass repeats the same `prepare` call to share the work of syncing contacts in small groups. It never creates a second send if Resend's reply is lost. It reads the same Broadcast until it can say what happened. `stop` cancels a scheduled Broadcast before its ten-minute hold expires. If sending has already begun it stops the remaining messages when Resend confirms cancellation. If the provider's answer is unclear, look up that edition in Resend before making changes there. A canceled edition stays stopped.

An edition (list and date) belongs to the way that begins it: `/hass/issue` answers 409 for one that Broadcasts has or had, and `/hass/broadcast` answers `invalid` for one that `/hass/issue` has begun. `stop` also ends the second tries of `/hass/issue` for that edition.

The free Marketing plan handles up to 1,000 contacts. Confirmation and hike reservation mail still use the transactional quota. Use a Resend team dedicated to the Shack. The Worker accepts only the one shop's approved credentials, and the Worker secret for Broadcasts needs Resend Full access. Keep click and open tracking off.

### Earlier Hass version

The `/hass/issue` batch route remains for the earlier version. Its existing quotas, idempotency and result fields apply only to that protocol.

- **Free plan:** an issue fills a day up to 75 mails, so that sign-ups still get theirs. The rest waits: call again the next day (Resend's day starts at midnight UTC). An issue can go out until 14 days after its date, about 1,000 readers. On Resend's paid plan raise `all` and `news` in `MAILS`; one call still sends at most 100.
- **`stopped`** is mostly Resend's own word for a no, for example `daily_quota_exceeded`. After the first try of a batch nobody in it got it, and they are `waiting` again; after a second try they stay `unsure`.
- **`unsure`:** no clear answer came. Call again within 23 hours: Resend doesn't send the same batch twice. An hour after that it counts as sent, so somebody may miss an issue, but nobody gets it twice.
- **Said yes to that list after it began:** the next issue. So who leaves, is forgotten and comes back never gets one twice, and we keep no trace of who left. An issue begins with its first batch, not while nobody is on the list.
- **Once begun, the words are fixed.** Another text under the same date is refused, and so is an older issue.
- **One issue after the other:** while a batch of an earlier issue has no clear answer, the newer one waits (`stopped` says so). Call the earlier one again; without that the newer one waits 24 hours. That nobody gets an issue twice is the promise here; the order is kept as far as we can see it. If Resend handled a call more than an hour late, after giving no answer for a day, somebody could read the two the wrong way round.
- This service can't know that Mike said yes. Hass must hold his yes to exactly these words before it calls.

## Deploying

By Graham, on his own computer, signed in to the account that holds avoshack.com. GitHub is not connected to that account, on purpose. From the reviewed commit:

```sh
cd deploy/club-worker
npx wrangler@4.177.0 login && npx wrangler@4.177.0 whoami
CLOUDFLARE_ACCOUNT_ID=... npx wrangler@4.177.0 deploy
npx wrangler@4.177.0 logout
```

The first deploy makes the database and the DNS name. Later ones find them by name. Graham enters `RESEND_KEY` and `HASS_KEY` as Worker secrets. Visit `/api` once after deployment to initialize the switch. The public response should show `"acceptsSubmissions":false`.

**Undo:** in the dashboard, Deployments, Rollback; or take off the domain `club.avoshack.com`. The pages then say that sign-up isn't open. The data stays.

After Graham's test entry went all the way and the approved site pages point at the Worker, Graham opens the forms in **D1 → avoshack-club → Console** with `UPDATE club_settings SET signup = 'open' WHERE id = 1 AND signup = 'test';`. `GET /api` then reports `"acceptsSubmissions":true` and the test forms on `workers.dev` close. To close both sets of forms, use `UPDATE club_settings SET signup = 'closed' WHERE id = 1;`. Neither change requires a Worker deployment. A backed-up database can contain an earlier switch value. Recheck it after a restore.

## Known limits

- At most 95 mails a day in all (Resend's free plan stops at 100), and 20 before the opening. After that the news form says that it can't send, and a place is saved without a mail.
- A place needs no confirmed address, so that it is certain at once. Somebody could take places with made-up addresses; the limit is ten forms a minute from one visitor.
- An address that had its three or six mails gets no more, a confirmation or a cancel link included, and the page can't say so: it would tell a stranger that we know
  the address. An empty mail goes to Resend's own test address instead, so that the answer is the same, and it counts in the day's 95.
- The answer to a sign-up never says whether we know the address. But the places left are public: somebody who signs up a stranger's address for a hike and sees
  the number stay the same knows that this person had a place already. That person gets a mail about it, within the limits above. So the number of guests is not published.
- When Mike cancels or moves a hike, nobody is written to by itself.

Tests: `python3 -B -m unittest hass.tests.test_club_worker` (needs node 22, no network).
