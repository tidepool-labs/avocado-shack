# Version A of the shop pages

Graham approved these pages on December 28, 2026 (decision SHACK-A-1228, preview AGE-8150 cbc09ecd).

The live website is built from the private writer checkout, whose page templates are newer than the ones in
`hass/templates`. This folder holds the approved page sources. The operator copies them over the same paths in the
writer as one signed commit, then releases with the ordinary website command. Nothing here is served or read by Hass
at run time.

- `hass/templates/home/market.json` switches on the two shelves in `hass/sitegen.py`. It names the listings that open
  each shelf and the pictures (by SHA-256) that stay hidden until a better photo exists. A new picture of a listing
  has another digest, so it shows by itself. A source without this file builds exactly as before.
- `home/newsletter-nav.html`, `home/newsletter-footer.html`, `home/footer.html`, `home/hike-nav.html`,
  `home/hike-footer.html` and `newsletter.css` are unchanged copies from the writer, so the set is complete.
- `shop.js` has two parts: Hass's private listing pictures (as before) and the public market.

- `home/club-news.html` and `home/club-hikes.html` are the sign-up forms (AGE-10269), `home/club-top.html` the link to the first. They are on the pages only while the writer also has
  `home/club.json` with `{"service": "https://club.avoshack.com", "forms": ["news", "hikes"]}`, or one of the two (the newsletter's form changes the page
  with Michael's letter, the hiking forms don't). That one file opens them, together with the privacy words, and
  taking it away closes them. It is not in this folder, on purpose: it comes after Graham's test (deploy/club-worker/README.md).
  To stop sign-ups for a while, set `"OPEN": "no"` in the service instead: then the pages say so, and the privacy words stay while entries are kept.

Release order: install the runtime with this `sitegen.py` first, then the writer commit. Undo runs the other way round:
website first, then the runtime. An older runtime refuses the new card template and publishes nothing.
