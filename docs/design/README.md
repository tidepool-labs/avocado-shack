# Avocado Shack · Mobile storefront design review

**Design review · December 4, 2026**

Direction A was selected for a private phone preview on December 5. [Preview implementation](../../previews/produce-counter/README.md).

The review compares five directions and shows example future prices, stock and fulfillment. The selected preview uses the existing in-person catalog and original gallery renders.

| Open | What’s inside |
| --- | --- |
| [Phone-readable review PDF](review.pdf) | Five shop, product and cart flows on mobile first, followed by ten desktop adaptations and a comparison. |
| [Editable review board](board.html) | Open locally in a browser after downloading the folder or cloning the branch. Uses local CSS, images and JavaScript with no service dependencies. |
| [Audit and screenshots](AUDIT.md) | Ranked findings, observed values, actual mobile captures, accessibility checks and limits. |
| [Full proposed guide](brand-guide.pdf) · [Editable guide](brand.html) | Brand profile, existing mark, typography, colors, scale, components, photos and usage. |
| [One-page proposed guide](brand-one-page.pdf) | Quick reference for the shop team. |
| [Asset and license manifest](ASSETS.md) | Photo provenance, transformations and usage. |
| [CSS examples](tokens.css) · [DTCG-style JSON](tokens.json) | Direction A values. Documentation examples only. |

## Recommendation

**A · Compact produce counter.** Keep a truthful pickup line and three scannable facts close together: product, price per unit and stock. Use actual shelf crops and carry the large photo above the name on the narrow product page. This gives up the immersive opening of the farmstand and the full department landing of the grocer. It gives a repeat shopper a faster way to compare food without losing the Morro Bay shop identity.

The public capture has no online checkout. Before offering an order, confirm which items can be bought online, exact units and selling prices, stock behavior, pickup timing and whether delivery is offered. Check the selected direction on a physical phone. The wireframes record the pre-selection review. The guide and token paths remain stable. The chosen preview does not authorize any commerce or production rollout.

## Reproduce

- With Playwright 1.63.0 and axe-core 4.11.1 available to Node, run `node scripts/audit.cjs` and `node scripts/manual.cjs` from this folder. Set `AUDIT_OUT` to a scratch folder for a fresh run. Scripts perform read-only page navigation and check simulated viewports. Review captures before any commit.
- Run `python scripts/annotate.py` with Pillow to recreate the three marker overlays from the saved 390 px captures.
- Run `node scripts/render.cjs` to print the local HTML to the three PDFs in this folder. `board.js` holds shared example products and layouts. `brand.js` calculates contrast from the displayed swatches. Both HTML files can be opened directly without a build step.
- [DTCG FAQ](https://www.designtokens.org/faq/) describes the token format. The JSON uses typed values and local aliases. Keep the CSS and tokens in design documentation.

## Evidence record

Audited the public site at 360 and 390 px before 430 and 1440 px. The deploy and repository revisions are pinned in the audit. Reviewed the 15 phone and ten desktop compositions, photo ordering and no horizontal page overflow at 390 px. Project work is scoped entirely to this folder. Use the [audit](AUDIT.md) for the checks and the [review PDF](review.pdf) for the layouts.

At the 390 px review viewport, the first price appears about 252 px down the A shop frame. B is at 338 px, C at 264 px, D at 194 px and E at 297 px. These are position checks, not measured browsing speed. The editable board passed page and screen overflow checks at 360, 390, 430 and 1440 px. [Wireframe measurements](evidence/wireframe-layouts.json).
