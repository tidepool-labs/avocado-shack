# Version A of the shop pages

Graham approved these pages on December 28, 2026 (decision SHACK-A-1228, preview AGE-8150 cbc09ecd).

The live website is built from the private writer checkout, whose page templates are newer than the ones in
`hass/templates`. This folder holds the approved page sources. The operator copies them over the same paths in the
writer as one signed commit, then releases with the ordinary website command. Nothing here is served or read by Hass
at run time.

- `hass/templates/home/market.json` switches on the two shelves in `hass/sitegen.py`. It names the listings that open
  each shelf and the pictures (by SHA-256) that stay hidden until a better photo exists. A new picture of a listing
  has another digest, so it shows by itself. A source without this file builds exactly as before.
  Two optional choices, off here: `withdrawHeld` also removes the files of held pictures, and `keepNewsletter` leaves the
  asset links of the newsletter page alone, so a writer that keeps its own newsletter template keeps the published page.
- `home/newsletter-nav.html`, `home/newsletter-footer.html`, `home/footer.html`, `home/hike-nav.html`,
  `home/hike-footer.html` and `newsletter.css` are unchanged copies from the writer, so the set is complete.
- `shop.js` has two parts: Hass's private listing pictures (as before) and the public market.

Release order: install the runtime with this `sitegen.py` first, then the writer commit. Undo runs the other way round:
website first, then the runtime. An older runtime refuses the new card template and publishes nothing.
