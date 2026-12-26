# Part 1, points 3 to 8: the console port with nothing real on it

After points 1 and 2 of CONSOLE-GO-LIVE.md. Both doors (`hass-console-door@a` and `hass-console-door@b`) hold the port, and the console is stopped. Never send a real cookie or form. Take off the routes first if a check fails.
```sh
stand() { python3 -B -I deploy/console-worker/stand_in.py "$@"; }
marks=/private/new-marks.jsonl; log=/private/new-witness.jsonl # choose new paths in a private directory
stand --make "$marks" && stand --port 8471 --log "$log" --minutes 60 --marks "$marks"
```
In another shell from the same directory, define `stand`, `marks` and `log` as above, then:
```sh
out=$(mktemp -d "$marks.out.XXXXXXXX") || exit 1
sent() { stand --sent "$1" --marks "$marks"; }
got() { stand --got "$1" "$2" --marks "$marks"; }
show() ( ids=$1; shift; : >"$out/head"; : >"$out/body"; status=$(curl -q -sS -D "$out/head" -o "$out/body" -w '%{http_code}' "$@") || status=000
  cat "$out/head" "$out/body"; for n in $ids; do got "$n" "$status" || exit; done; )
get() ( n=$1; shift; m=$(sent "$n") && show "$n" -b "probe=$m" "$@"; )
u=https://theavocadoman.com; t='Content-Type: application/x-www-form-urlencoded'
```
Stamp immediately before sending. Don't retry or follow redirects. Run tries at least two minutes from either end of listening. Keep both files and the displayed answers private. Two minutes after the last try both routes come off, while the witness still listens; look from outside that they are gone. Then let it end by itself. Only after that can the table say yes: run `stand --read "$log" --marks "$marks"`. A `000` (no whole answer seen) is unclear, never right. Any unmarked arrival from two minutes before a try to two minutes after its last noted answer can be a lost mark, even when the expected copies arrived.
For `unclear` rows only, run `stand --again NUMBER... --read "$log" --marks "$marks"`, start the witness again with the same `--log` and `--marks`, and send only those tries with the commands below. Always repeat 71 and 72 together, and 801 to 821 together, also when one of them is wrong; what was wrong stays in the table, and then only a new run with new files can be all right. The table uses each try's newest round.
The framing check reports extra bytes the witness saw before answering, not bytes that might have come later.

### 3. The doors
```sh
get 31 "$u/admin/"; get 32 "$u/admin"
i=32; for p in /administrator / '/admin?x' /admin/other '/admin/sign-in?x'; do i=$((i+1)); get "$i" "$u$p"; done
get 38 http://theavocadoman.com/admin/; get 39 https://www.theavocadoman.com/admin/
get 301 "https://$workers_dev_host/admin/"; get 302 "https://$preview_host/admin/"
get 303 -X PUT "$u/admin/"; get 304 --path-as-is "$u/%61dmin/"
```
Use the actual workers.dev and preview hostnames. When nobody answers for 39, 301 or 302 at all (`000`), look in the account that the name is off, then `stand --again` for that number and, while the witness listens again, `sent NUMBER` and by hand `got NUMBER none`. 31 and 32: once (`/admin` gives 404). Check the first three in the loop still reach the shop. The others never reach the port (PUT gives 405), except 304 can arrive once as `/admin/`.
### 4. What can be a form
```sh
get 41 --http1.1 -H "$t" -H "$t" --data 'a=b' "$u/admin/sign-in"
get 42 -H "$t" -H 'Content-Encoding: gzip' --data 'a=b' "$u/admin/sign-in"
printf 'a=%033000d' 0 | get 43 -H "$t" --data-binary @- "$u/admin/sign-in"
```
41 to 43: never. For exact framing use TLS over HTTP/1.1; send one harmless POST per connection, never a follow-on request:
```sh
raw() { timeout 40 openssl s_client -quiet -brief -alpn http/1.1 -connect theavocadoman.com:443 -servername theavocadoman.com -verify_hostname theavocadoman.com -verify_return_error; }
rawgot() ( raw >"$out/body" 2>"$out/tls" || :; read -r proto status rest <"$out/body" || :; status=${status%"$(printf '\r')"}
  case "$proto:$status" in HTTP/1.[01]:[1-5][0-9][0-9]) grep -qx "$(printf '\r')" "$out/body" || status=000;; *) status=000;; esac
  cat "$out/tls" >&2; cat "$out/body"; got "$1" "$status"; )
head4() { printf 'POST /admin/sign-in HTTP/1.1\r\nHost: theavocadoman.com\r\nConnection: close\r\n%s\r\nCookie: probe=%s\r\n' "$t" "$1"; }
m=$(sent 44) && { head4 "$m"; printf 'Content-Length: 3\r\nContent-Length: 3\r\n\r\na=b'; } | rawgot 44
m=$(sent 45) && { head4 "$m"; printf 'Content-Length: 4\r\n\r\na=b'; } | rawgot 45
m=$(sent 46) && { head4 "$m"; printf 'Content-Length: 13\r\nTransfer-Encoding: chunked\r\n\r\n3\r\na=b\r\n0\r\n\r\n'; } | rawgot 46
```
44 to 46: absent, or once as a clean form `a=b`. On 45 the Worker gives up after 25 seconds and answers 400. An answer whose headers are not all there is noted as 000.
### 5. Cut off, then no answer
```sh
cut() ( rc=0; saw=$(curl -q -sS --http1.1 -m 5 -o "$out/body" -w '%{http_code} %{size_upload} %{time_starttransfer}' -H "$t" -H 'Content-Length: 30' -b "probe=$2" --data 'a=' "$u/admin/sign-in") || rc=$?
  echo "curl $rc, answer, bytes sent, first byte back after: $saw"; if [ "$rc $saw" = '28 000 2 0.000000' ]; then status=cut; else status=000; fi; got "$1" "$status"; )
m=$(sent 51) && { head4 "$m"; printf 'Content-Length: 30\r\n\r\na='; } | rawgot 51
m=$(sent 53) && cut 53 "$m"
m=$(sent 52) && show 52 -H "$t" --data "probe=$m" "$u/admin/code"
```
51: never, and like 45 it gets its 400 after 25 seconds. 408 is right too. 53: never; here curl sends 2 of 30 bytes, says so, and hangs up after 5 seconds; `cut` only when not one byte came back (the last number is 0.000000). 52: exactly once, full form; visitor gets 503, not a stand-in page.
### 6. What went there and came back
```sh
m=$(sent 61) && { show 61 -b "probe=$m" "$u/admin/" && show 61 -b "probe=$m" "$u/admin/"; }
m=$(sent 62) && show 62 -H 'Origin: https://theavocadoman.com' -H 'Sec-Fetch-Site: same-origin' -b "__Host-console=standin-answer-console; __Host-device=standin-answer-device; __Host-code=standin-answer-code; probe=$m" "$u/admin/account"
```
61: twice. On each response see three separate `Set-Cookie` lines, `Cache-Control: no-store, private, max-age=0`, the stand-in's own content policy unchanged and no added script. 62: once, all three header checks right; use GET (the Worker refuses POST there).
### 7. Nothing on the way keeps the marks
```sh
m=$(sent 71) && f=$(sent 72) && show '71 72' -H "$t" -b "probe=$m" --data "probe=$f" "$u/admin/sign-in"
get 73 "$u/"
```
71 and 72: once, on the same log row; visitor gets 303 to `./`. 73: never. Look for none of the marks or dummy cookie values in the Worker, site or tunnel logs. Keep the tunnel at info, never debug.

### 8. Too many forms from one address
```sh
form() ( n=$1; shift; m=$(sent "$n") && show "$n" -H "$t" --data "probe=$m" "$@" "$u/admin/sign-in"; )
for i in $(seq 801 820); do printf 'Try %s\n' "$i"; form "$i"; done
form 821 --interface "${second_iface:?choose an interface with a different public address}"
```
Do 801 to 820 within a minute after a quiet minute; when it took longer, or 801 is refused already, the table calls all of them unclear. Keep `cf-ray` by try. Locations count separately and the limit is approximate: the last forms at the same location should get 429 (zero arrivals); 303 expects one. 821 must get 303 and arrive once. Without a single 429 the table calls all of them wrong. Check the 429s are the late forms, as well as the table's `All right` line.
