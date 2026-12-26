# Part 1, points 3 to 8: the console port with nothing real on it

After points 1 and 2 of CONSOLE-GO-LIVE.md. Both doors (`hass-console-door@a` and `hass-console-door@b`) hold the port, and the console is stopped: beside it this doesn't start. Never send a real cookie or form. Take off the routes first if a check fails.
```sh
stand() { python3 -B -I deploy/console-worker/stand_in.py "$@"; }
marks=/private/new-marks.jsonl; log=/private/new-witness.jsonl # choose new paths in a private directory
stand --make "$marks" && stand --port 8471 --log "$log" --minutes 60 --marks "$marks"
```
In another shell from the same directory, define `stand`, `marks` and `log` as above, then:
```sh
sent() { stand --sent "$1" --marks "$marks"; } # stamps now, prints that try's mark
get() { m=$(sent "$1") || return; shift; curl -isS -b "probe=$m" "$@"; }
u=https://theavocadoman.com; t='Content-Type: application/x-www-form-urlencoded'
```
Stamp immediately before sending; don't retry or follow redirects. Start tries at least two minutes after listening and finish at least two minutes before it ends. Save status, headers and body privately. After it ends, `stand --read "$log" --marks "$marks"` repeats the table. An absence needs a quiet two minutes on either side; an unmarked arrival can mean a lost mark. On `unclear`, send it again with a fresh marks file and log. Keep both files private.

### 3. The doors
```sh
get 31 "$u/admin/"; get 32 "$u/admin"
i=32; for p in /administrator / '/admin?x' /admin/other '/admin/sign-in?x'; do i=$((i+1)); get "$i" "$u$p"; done
get 38 http://theavocadoman.com/admin/; get 39 https://www.theavocadoman.com/admin/
get 301 "https://$workers_dev_host/admin/"; get 302 "https://$preview_host/admin/"
get 303 -X PUT "$u/admin/"; get 304 --path-as-is "$u/%61dmin/"
```
Use the actual workers.dev and preview hostnames. 31 and 32: once (`/admin` gives 404). Check the first three in the loop still reach the shop. The others never reach the port, except 304 can arrive once as `/admin/`.

### 4. What can be a form
```sh
get 41 --http1.1 -H "$t" -H "$t" --data 'a=b' "$u/admin/sign-in"
get 42 -H "$t" -H 'Content-Encoding: gzip' --data 'a=b' "$u/admin/sign-in"
printf 'a=%033000d' 0 | get 43 -H "$t" --data-binary @- "$u/admin/sign-in"
```
41 to 43: never. For exact framing use TLS over HTTP/1.1; send one harmless POST per connection, never a follow-on request:
```sh
raw() { timeout 8 openssl s_client -quiet -alpn http/1.1 -connect theavocadoman.com:443 -servername theavocadoman.com -verify_hostname theavocadoman.com -verify_return_error; }
head4() { printf 'POST /admin/sign-in HTTP/1.1\r\nHost: theavocadoman.com\r\nConnection: close\r\n%s\r\nCookie: probe=%s\r\n' "$t" "$1"; }
m=$(sent 44) && { head4 "$m"; printf 'Content-Length: 3\r\nContent-Length: 3\r\n\r\na=b'; } | raw
m=$(sent 45) && { head4 "$m"; printf 'Content-Length: 4\r\n\r\na=b'; } | raw
m=$(sent 46) && { head4 "$m"; printf 'Content-Length: 13\r\nTransfer-Encoding: chunked\r\n\r\n3\r\na=b\r\n0\r\n\r\n'; } | raw
```
44 to 46: absent, or once as a clean form `a=b`. The timeout on 45 ends the incomplete upload.

### 5. Cut off, then no answer
```sh
m=$(sent 51) && { head4 "$m"; printf 'Content-Length: 30\r\n\r\na='; } | raw # stop the TLS client if still waiting
m=$(sent 52) && curl -isS -H "$t" --data "probe=$m" "$u/admin/code"
```
51: never. 52: exactly once, full form; visitor gets 503, not a stand-in page.

### 6. What went there and came back
```sh
get 61 "$u/admin/" "$u/admin/"
m=$(sent 62) && curl -isS -H 'Origin: https://theavocadoman.com' -H 'Sec-Fetch-Site: same-origin' -b "__Host-console=standin-answer-console; __Host-device=standin-answer-device; __Host-code=standin-answer-code; probe=$m" "$u/admin/account"
```
61: twice. On each response see three separate `Set-Cookie` lines, `Cache-Control: no-store, private, max-age=0`, the stand-in's own content policy unchanged and no added script. 62: once, all three header checks right; use GET (the Worker refuses POST there).

### 7. Nothing on the way keeps the marks
```sh
m=$(sent 71) && f=$(sent 72) && curl -isS -H "$t" -b "probe=$m" --data "probe=$f" "$u/admin/sign-in"
get 73 "$u/"
```
71 and 72: once, on the same log row; visitor gets 303 to `./`. 73: never. Look for none of these marks or `standin-answer-console`, `standin-answer-device`, `standin-answer-code` in the Worker, site or tunnel logs. Keep the tunnel at info, never debug.

### 8. Too many forms from one address
```sh
form() { m=$(sent "$1") && curl -isS -H "$t" --data "probe=$m" "$u/admin/sign-in"; }
for i in $(seq 801 820); do printf 'Try %s\n' "$i"; form "$i"; done
m=$(sent 821) # immediately send from a genuinely different address: curl -isS -H "$t" --data "probe=$m" "$u/admin/sign-in" (carry just this mark)
```
Do 801–820 within a minute after a quiet minute. Record `cf-ray` and status by try. Locations count separately and the limit is approximate: the last forms at the same location should get 429; accepted ones should get 303. Enter each observed status using `stand --rate NUMBER STATUS --marks "$marks"`: 429 expects zero, 303 expects one. 821 must get 303 and arrive once. Check these client outcomes as well as the table's `All right` line.
