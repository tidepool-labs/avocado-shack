# Avocado Shack storefront audit

**December 4, 2026 · Design review before launch**

The public storefront is useful for browsing food and planning an in-person visit. An online shopper can find a product name and read its story, but the served site provides no price, selling unit, item availability, online fulfillment or path to checkout. Those are the first launch requirements for commerce. The current catalog is operating as a catalog.

## Environment and journey

- Served site: [homepage](https://theavocadoman.com/) and [direct Hass avocado link](https://theavocadoman.com/?item=photo-product-001). Public deployment revision at capture: `d73250a7209465d935f6f6225444d17bec8d17b3`. The served catalog and shop script Git blob hashes matched that deployment; [response hashes](evidence/measurements.json) pin observed bytes. Design branch starts at the requested GitHub source revision `137c4dfb37594ced9f2e4c853f7b5d4be15deb67`. The source baseline and served deployment are separate.
- Measured December 4 at 11:26 a.m. Pacific using Chromium 153.0.8010.12, Playwright 1.63.0 and axe-core 4.11.1 on macOS. Checked **360×800 then 390×844**, with mobile viewport and touch emulation. Followed with **430×932** phone emulation and **1440×900** desktop. Device pixel ratio was 1 for the primary captures. No physical phone, Safari, VoiceOver or live checkout was tested.
- Starting from home, tapped **The Food**, then scrolled to find Raspberries and its maker. The list loaded 170 distinct cards with no price or stock labels in the complete 390 px pass. The avocado link loaded and focused the correct card at every width. Its mobile photo appears above the name, with a 4:3 image area of 324×243 at 360 and 351×263 at 390. Retain that order and meaningful image size.
- The visit page area shows 2190 Main Street and shop hours. Public pages showed no online pickup/delivery terms, cart entry, or purchase controls. Read-only GETs to `/cart` and `/checkout` returned 404. Cart, live sold-out, stock changes, fulfillment, fees, payment, checkout errors and an order were unavailable for verification. A deliberately unlisted product link and the site 404 were safe error checks.
- All screenshots depict public pages in clean browser sessions. No customer information, account UI or submissions were captured.

| Width | Home, first screen | Tapped The Food | Direct item | First food tile from top |
| --- | --- | --- | --- | ---: |
| 360×800 | [Capture](evidence/360-home.png) | [Capture](evidence/360-catalog.png) | [Capture](evidence/360-item.png) | 1,514 px |
| 390×844 | [Capture](evidence/390-home.png) | [Capture](evidence/390-catalog.png) | [Capture](evidence/390-item.png) | 1,411 px |
| 430×932 | [Capture](evidence/430-home.png) | [Capture](evidence/430-catalog.png) | [Capture](evidence/430-item.png) | 1,352 px |
| 1440×900 | [Capture](evidence/1440-home.png) | [Capture](evidence/1440-catalog.png) | [Capture](evidence/1440-item.png) | 1,155 px |

## Findings ranked for a commerce launch

| Priority | Evidence and viewport | Observation and why it matters | Recommendation |
| --- | --- | --- | --- |
| **Launch blocker** | [A1 · Direct item, annotated](evidence/annotation-item.png), 390×844 and [360×800](evidence/360-item.png) | Photo and story load. Price, selling unit and stock are absent. The shopper cannot know the cost of a basket, item, or pound or whether it can be bought. | Show amount and unit in a single line with available/sold-out status next to it. Use verified prices and units only. Suppress purchase when availability is unknown or sold out. Keep the large image above the name. |
| **Launch blocker** | [Direct product](evidence/390-item.png) and [checkout 404](evidence/390-checkout-404.png), 390×844 | There is no purchase action, cart or reachable checkout. Address and hours are useful for visits and do not tell a shopper when an online order is ready or what delivery costs. | Add one primary action per decision. Put fulfillment mode, location and any applicable timing or fees beside the purchase decision and repeat the selected mode in cart. Verify checkout and error recovery in an isolated test before launch. |
| **Launch blocker** | [Text at 200%](evidence/390-text-200.png), 390×844 emulated | Doubling existing CSS font sizes and line heights expands the layout viewport to 417 CSS px on a 390 px device viewport. The caption intrudes into the next section. Normal size has no horizontal overflow. Enlarged text should reflow without shrink-to-fit or collisions. | Put caption below the image in normal flow at narrow or enlarged sizes and let header links wrap with no fixed height. Retest with a real phone’s text settings and a 320 CSS px reflow viewport. |
| **Next improvement** | [A2 · Home, annotated](evidence/annotation-home.png) 390×844, [360×800](evidence/360-home.png) | Full announcement, brand strip, three nav links, 270 px shop photo and editorial title precede the goods. The food link sits around y=176–220, toward the top of a one-handed phone grip. A visitor must make a deliberate nav jump or scroll past the opening screen. | Use a compact store bar and a useful food row in the first screen. Keep one obvious Food entry and place future cart access in a reachable location. Preserve local address and compact store photography. |
| **Next improvement** | [A3 · Catalog, annotated](evidence/annotation-catalog.png) and [Raspberries](evidence/390-find-berries.png), 390×844 | Continuous loading worked. The first two cards carry the same illustration lighting, source prompt and paragraph structure. Scanning 170 products one at a time makes finding known items slow. | Keep full stories and producer details on product views. Use item rows and let shoppers jump to useful food groups. Source claims, maker location and organic status should be specific and verified. |
| **Next improvement** | [Missing direct link after scrolling](evidence/390-item-missing-scrolled.png) and [its initial screen](evidence/390-item-missing.png), 390×844 | The missing-item message exists but is below the viewport and the query is removed. On landing the page looks like a normal visit. A shopper may think the link opened the wrong store. | Show an immediate message at the destination with “Browse the food.” Preserve the user’s intent, especially for a seasonal return visit. Test announcement and keyboard focus. |
| **Polish** | [A2 · Home](evidence/annotation-home.png) and [A3 · Catalog](evidence/annotation-catalog.png), 390×844 | Terracotta is used for both a lyrical headline and the unknown-source line. The different creams and contained stock-like imagery make secondary details as visually emphatic as market information. | Keep the warm cream and forest base. Give Soil a job in focus, errors and sold-out text. Keep store photos visibly authentic and use quiet dividers to distinguish content rather than adding another color or badge. |

## What to keep and what to simplify

- **Keep:** real Morro Bay shop photo, local address, existing logo, Georgia and Arial pairing, grower credit, and the direct-link focus and image order. The first photo tells customers this is an actual market. The accessible illustration alt text is useful where a photo is still missing.
- **Simplify:** In A2, “A little market. A lot to discover.” and the two uppercase introductions compete with the concrete reason to visit. Use “Food at the Shack” near the list and put the longer welcome below it. In A3, repeated origin prompts occupy the most accent color. Show a specific grower and town where known, or move the neutral prompt into product detail. The repeating illustration backgrounds flatten differences among foods. Use verified product crops when available and keep existing illustration disclosure on any assets that remain illustrative.
- No gradients were visible in the audited journey, and no decorative badge interrupted the sampled product decision. Organic can be useful when documented. Avoid a badge for routine “New” or “Featured” content if it competes with stock and price. There is no Add to cart on the served site to compare against today. In the proposals it is the only filled action on the product screen.
- Desktop's wider product grid makes visual browsing easier. The phone needs its own shorter list and a clear photo-to-price-to-action order rather than miniature desktop tiles.

## Typography and interaction inventory

Values below are measured at 390 px unless marked otherwise. [Computed styles and spacing](evidence/measurements.json) include all widths.

| Element | Typeface · size / line height · weight | Spacing and appearance |
| --- | --- | --- |
| Body | Arial/sans-serif · 16 / 25.6 px · 400 | Forest ink `#214D3D` on cream `#FAF7EF`. |
| Main nav | Arial · 12 / 19.2 px · 400 | Food 51×44 px. Desktop 14 / 22.4 px and 60×44 px. Text links, no button fill. |
| Logo text | Arial · 16 / 25.6 px · 700 | Header around 132 px high with 12 px top/bottom and 19.5 px side padding. |
| Hero title | Georgia/serif · 42 / 44.94 px · 400 | −1.68 px tracking, 24 px below. Desktop 72 / 77.04 px. Italic line uses terracotta `#AC4828`, hero panel `#EEEADD`. |
| Market heading | Georgia · 32 / 34.24 px · 400 | 20 px below. Market side gutter 19.5 px at 390 and 18 px at 360. |
| Product name | Georgia · 24 / 27.6 px · 400 | 22 / 25.3 px at 360. 7 px below; 112 px tile photo at 390, 94 at 360. Direct link switches to large photo above. |
| Maker, origin, story | Arial · 11 / 16.5 px · 700; 12 / 18 px · 400; 15 / 24.75 px · 400 | Maker has 5 px below. Origin is terracotta with 7 px below. Stories occupy full card width with neutral rules. |
| Maker disclosure | Arial · 12 / 18 px · 700 | 44 px tall; 2 px focus outline. Nav/action links have a 3 px terracotta outline. |
| Buttons | Main visit action is a text link; no shopping button to inspect | Footer Privacy and catalog fallback are flat text controls, no rounded filled checkout treatment. |

### Accessibility and manual checks

- **Axe-core:** zero violations on initial home and avocado direct-link states across all four widths with WCAG A/AA tags enabled. One `aria-prohibited-attr` result per state remained incomplete and needs human review. The run covers captured states and initially rendered content, and is not a WCAG certification.
- **Contrast [1.4.3 / 1.4.11]:** calculated from sampled colors. Forest on cream **8.94:1**; terracotta on cream **5.28:1**; terracotta on the tinted hero **4.70:1**; white on forest **9.57:1**. The tested text pairs pass 4.5:1. Browser-default link focus on the item and the terracotta keyboard outline were visible in their captured states. Verify new controls, muted styles and image text pairings separately.
- **Keyboard [2.1.1 / 2.4.7 / 2.4.11]:** skip link, visit link, brand, navigation and maker controls received focus. After allowing the smooth scroll to settle, the first eight targets at 390 were visible and their centers were unobscured. [Maker focus capture](evidence/390-maker-focus.png) and [test data](evidence/manual.json).
- **Targets and thumb reach [2.5.8]:** sampled navigation/maker targets meet 24×24, with 44 px height. Thumb reach is a layout judgment from emulation. No open drawer, native keyboard or real phone grip was tested. Use 44–48 px controls in proposals and verify tap adjacency during implementation.
- **Resize and reflow [1.4.4 / 1.4.10]:** no measured horizontal overflow at the four default widths. The 200% text-only simulation is direct style instrumentation, not OS text scaling. It exposed the caption and width problem above. No claim of full 320 px reflow or 400% browser-zoom conformance.
- **Sticky controls:** no visible fixed/sticky shopping controls in audited states. Therefore there was no obstruction from a sticky cart during the test. For a future bottom action, reserve its full height plus the device safe area and ensure focused controls can scroll above it.

## References used

- [Playwright emulation](https://playwright.dev/docs/emulation) and [axe-core](https://github.com/dequelabs/axe-core) for repeatable browser checks.
- [WCAG 2.2](https://www.w3.org/TR/WCAG22/) for contrast, resize, reflow, focus and target criteria.
- [Baymard mobile ecommerce research](https://baymard.com/research/mcommerce-usability) for list scannability, clear selection and early fulfillment information.
- [Anthropic frontend-design checklist](https://github.com/anthropics/skills/blob/main/skills/frontend-design/SKILL.md) for a critique of hierarchy, typography, color and generic treatments. No artwork or style was copied.

### Annotation keys

- **A1, direct item:** ① Large 4:3 image position to retain. ② Item name appears without selling unit, price or stock. ③ Story has no nearby shopping or fulfillment decision.
- **A2, home:** ① Food is the only entry into the catalog from the first screen. ② Real store photo adds identity but occupies 270 px vertically. ③ Generic headline occupies the strongest visual tier while food starts below the fold.
- **A3, catalog:** ① Similar studio-style product illustration lighting. ② Accent repeats on an unknown-source prompt. ③ Full-length culinary descriptions interrupt the scan between foods.
