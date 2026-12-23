# The product picture standard, version floating-2

The values live in `style.json`; this page says what they mean. Change a value there, give it a new `version`, and have the result reviewed.

| What | Value | Why |
|---|---|---|
| Page colour | `#f7f2e7` | the background the live site has behind every product picture, in the grid and on the item page (`--gallery-paper` in `style.css` on the `hass/live` branch; `main` has an older copy without it). The picture itself is see-through, so the page shows |
| Canvas | 1080 x 1080 px, WebP, quality 82, outline lossless | sharp on a phone with three pixels per point |
| Bare frame | outer 3 percent, exactly the page colour | no photo box can show; measured at full size and at 430, 390 and 180 px |
| Product size | longest side 90 percent of the canvas; never enlarged more than 1.25 times | same size on the shelf; a small photo is refused rather than blown up |
| Ground line | low products are pulled 60 percent of the way to 94 percent of the height | jars and boxes stand on one line, a flat tray does not fall to the bottom |
| Light | on plain paper the paper is matched to the page colour, gain 0.8 to 1.5; in a busy place the photo keeps its own light | the pack keeps its own colours: at most 2.0 off on average, 8.0 at worst (Lab) |
| Shadow | nothing added. The photo's own soft shadow stays close round the product and fades out over 48 px | five review rounds preferred this to a drawn, a studio and a lifted shadow |
| Clear plastic | rims with strong bright and dark lines (18 levels each way) are kept whole, fading out over 44 px | a lip or a tab is packaging |
| Sharpening | 0.45 at 1.1 px, only fully inside the product, nothing under 1 level | gives back what shrinking takes; adds no edge |
| Source photo | at least 700 px on the short side | below that small print is mush |

Tested and not used: relighting with depth maps, Cycles studio shadows, a drawn contact shadow, a lifted shadow. They changed fine print more or looked like a photo box again.
