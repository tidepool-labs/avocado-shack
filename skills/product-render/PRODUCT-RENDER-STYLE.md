# The product picture standard, version floating-3

The values live in `style.json`; this page says what they mean. Change a value there, give it a new `version`, and have the result reviewed.

| What | Value | Why |
|---|---|---|
| Page colour | `#f7f2e7` | the background the live site has behind every product picture, in the grid and on the item page (`--gallery-paper` in `style.css` on the `hass/live` branch; `main` has an older copy without it). The picture itself is see-through, so the page shows |
| Canvas | 1080 x 1080 px, WebP, quality 82, outline lossless | sharp on a phone with three pixels per point |
| Bare frame | outer 3 percent, exactly the page colour | no photo box can show; measured at full size and at 430, 390 and 180 px |
| Product size | by the area one sees: its square root is 67 percent of the picture's side. Never wider than 92 or taller than 90 percent; never enlarged more than 1.25 times | a full basket and three spread-out avocados look equally large; at one length for all the basket looked huge. A small photo is refused rather than blown up |
| Ground line | low products are pulled 60 percent of the way to 94 percent of the height | jars and boxes stand on one line, a flat tray does not fall to the bottom |
| Light | on plain paper the paper is matched to the page colour, at most 25 percent lighter or darker and 10 percent between the colours; past that, and in a busy place, the photo keeps its own light | the pack keeps its own colours. Beyond that one even light change they may be 2.0 off on average and 8.0 at worst (Lab), measured against the untouched photo |
| Shadow | nothing added. The photo's own shadow is full where the goods touch the ground, falls off fast (cube of the distance) and is gone after 26 px | Graham's pick (2026-12-22): a compact contact shadow. A broad one kept at one strength looks like a smudge with a step |
| Clear plastic | rims with strong bright and dark lines (18 levels each way) are kept whole, fading out over 44 px | a lip or a tab is packaging |
| Sharpening | 0.45 at 1.1 px, only fully inside the product, nothing under 1 level | gives back what shrinking takes; adds no edge |
| Source photo | at least 700 px on the short side | below that small print is mush |

Tested and not used: relighting with depth maps, Cycles studio shadows, a drawn contact shadow, a lifted shadow. They changed fine print more or looked like a photo box again.
