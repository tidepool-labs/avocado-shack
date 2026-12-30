# Shack r5 private comparison

The renderer takes the ordinary writer's output from the signed r4e writer, `7dd0b3a407642fd3067e186524bbcce7e57ae556`. It adds a home scene and a separate food landing page. The writer still supplies its product addresses, pictured shelves, maker directory, hours and newsletter. The old home catalog URLs continue to work.

```sh
python3 -B storefront-designs/shack-r5/build.py <writer> <new-staging-directory> --prefix /hass/shack-r5 --reuse <r4e-mount>
node --test storefront-designs/shack-r5/display.test.cjs
```

The renderer needs Pillow. It trims transparent margins on cutouts that match the reviewed digests, leaving the writer's catalog assets intact. Each food and its reserves belong to one of four fixed weekly groups. Pacific time controls Monday rotation and both inclusive dates for Mike's exact deal text. The dated display revalidates its writer-built manifest while visible and on return to the page. With scripts off, the static cards use the same build's online catalog and carry no dated prices.

The design files have a separate entry point for the private comparison. The normal site and Hass workflow do not call it.
