# Part 1, points 3 to 8: the console port with nothing real on it

For the day, after points 1 and 2 (CONSOLE-GO-LIVE.md of the Clover lane, part 1). Never send a real cookie or form. Stop and take off the routes if a check fails.
Run `python3 -B -I deploy/console-worker/stand_in.py --port 8471 --log <new-file> --minutes 60`. Save the curl status, headers and body; don't follow redirects or retry.
In a shell: `u=https://theavocadoman.com; r=12345678; m() { printf 'standin-%s%08d' "$r" "$1"; }; t='Content-Type: application/x-www-form-urlencoded'`. Pick a fresh eight-digit `r` each run.
Read the table with `python3 -B -I deploy/console-worker/stand_in.py --read <file> --expect "$(m 33)"` (repeat `--expect` for all the marks being checked). A clean row has no framing faults. For marked rows inspect the ordered header pairs and form size/hash in the private log as needed, not in a chat or ticket.

### 3. The doors
```sh
curl -isS -b "probe=$(m 31)" "$u/admin/"; curl -isS -b "probe=$(m 32)" "$u/admin"
i=32; for p in /administrator / '/admin?x' /admin/other '/admin/sign-in?x'; do i=$((i+1)); curl -isS -b "probe=$(m "$i")" "$u$p"; done
curl -isS -b "probe=$(m 38)" http://theavocadoman.com/admin/; curl -isS -b "probe=$(m 39)" https://www.theavocadoman.com/admin/
curl -isS -b "probe=$(m 301)" "https://$workers_dev_host/admin/"; curl -isS -b "probe=$(m 302)" "https://$preview_host/admin/"
curl -isS -X PUT -b "probe=$(m 303)" "$u/admin/"; curl -isS --path-as-is -b "probe=$(m 304)" "$u/%61dmin/"
```
Use the actual workers.dev and preview hostnames from the account. 31 and 32: exactly once, clean, `/admin/` and `/admin` (the stand-in's bare path gives a marked 404). 33 to 39 and 301 to 303: never. Check the first three in the loop are still the shop's. 304: never or exactly once, clean, `/admin/`.

### 4. What can be a form
```sh
curl -isS --http1.1 -b "probe=$(m 41)" -H "$t" -H "$t" --data 'a=b' "$u/admin/sign-in"
curl -isS -b "probe=$(m 42)" -H "$t" -H 'Content-Encoding: gzip' --data 'a=b' "$u/admin/sign-in"
printf 'a=%033000d' 0 | curl -isS -b "probe=$(m 43)" -H "$t" --data-binary @- "$u/admin/sign-in"
```
41 to 43: never. For exact wire framing use TLS over HTTP/1.1; curl can pick, combine or recalculate framing and cannot reliably send these exact bytes or stop halfway. One harmless POST per connection, no follow-on request:
```sh
raw() { timeout 8 openssl s_client -quiet -alpn http/1.1 -connect theavocadoman.com:443 -servername theavocadoman.com -verify_hostname theavocadoman.com -verify_return_error; }
head4() { printf 'POST /admin/sign-in HTTP/1.1\r\nHost: theavocadoman.com\r\nConnection: close\r\n%s\r\nCookie: probe=%s\r\n' "$t" "$(m "$1")"; }
{ head4 44; printf 'Content-Length: 3\r\nContent-Length: 3\r\n\r\na=b'; } | raw
{ head4 45; printf 'Content-Length: 4\r\n\r\na=b'; } | raw
{ head4 46; printf 'Content-Length: 13\r\nTransfer-Encoding: chunked\r\n\r\n3\r\na=b\r\n0\r\n\r\n'; } | raw
```
44 to 46: never, or exactly once, clean, `/admin/sign-in` with form `a=b` (3 bytes, hash from `printf a=b | sha256sum`). No second request and no framing fault may reach the stand-in. A timeout on 45 ends the incomplete upload.

### 5. Cut off, then no answer
```sh
{ head4 51; printf 'Content-Length: 30\r\n\r\na='; } | raw   # stop the TLS client after the prefix if still waiting
curl -isS -H "$t" --data "probe=$(m 52)" "$u/admin/code"
```
51: never. 52: exactly once, clean, `/admin/code`, full form; the visitor gets a 503, not a stand-in page.

### 6. What went there and came back
```sh
curl -isS -b "probe=$(m 61)" "$u/admin/" "$u/admin/"
curl -isS -H 'Origin: https://theavocadoman.com' -H 'Sec-Fetch-Site: same-origin' -b "__Host-console=standin-answer-console; __Host-device=standin-answer-device; __Host-code=standin-answer-code; probe=$(m 62)" "$u/admin/account"
```
61: two clean visits, `/admin/`. On each response see three separate `Set-Cookie` lines, `Cache-Control: no-store, private, max-age=0`, the stand-in's exact content policy and no added script. 62: exactly once, clean, `/admin/account`; compare all three header values, including the full Cookie line, in the private JSON. Use GET: the Worker refuses POST there.

### 7. Nothing on the way keeps the marks
```sh
curl -isS -H "$t" -b "probe=$(m 71)" --data "probe=$(m 72)" "$u/admin/sign-in"; curl -isS -b "probe=$(m 73)" "$u/"
```
71 and 72: each exactly once on the same clean `/admin/sign-in` row; visitor gets 303 to `./`. 73: never. In the Worker, site and tunnel logs look for none of 71 to 73 or `standin-answer-console`, `standin-answer-device`, `standin-answer-code` from point 6. Keep the tunnel at info, never debug.

### 8. Too many forms from one address
```sh
for i in $(seq 801 820); do printf '%s\n' "$(m "$i")"; curl -isS -H "$t" --data "probe=$(m "$i")" "$u/admin/sign-in"; done
curl -isS -H "$t" --data "probe=$(m 821)" "$u/admin/sign-in"   # from a genuinely different address, not a header
```
Do the 20 within a minute after a quiet minute. Record `cf-ray` and the status against each mark; locations count separately and the limit is approximate. The last forms at the same location should get 429 (never in the table), accepted ones 303 (exactly once, clean, `/admin/sign-in`). 821: 303 and exactly once, clean.
