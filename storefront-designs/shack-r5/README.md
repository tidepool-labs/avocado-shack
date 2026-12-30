# Shack r5 private comparison

The renderer takes the ordinary writer's output from the signed r4e writer, `7dd0b3a407642fd3067e186524bbcce7e57ae556`. It adds a home scene and a separate food landing page. The writer still supplies its product addresses, pictured shelves, maker directory, hours and newsletter. The old home catalog URLs continue to work.

```sh
python3 -B storefront-designs/shack-r5/build.py <writer> <new-staging-directory> --prefix /hass/shack-r5 --reuse <r4e-mount>
node --test storefront-designs/shack-r5/display.test.cjs
```

The renderer needs Pillow. It trims transparent margins on cutouts that match the reviewed digests, leaving the writer's catalog assets intact. Each food and its reserves belong to one of four fixed weekly groups. Pacific time controls Monday rotation and both inclusive dates for Mike's exact deal text. The dated display revalidates its writer-built manifest while visible and on return to the page. With scripts off, the static cards use the same build's online catalog and carry no dated prices.

The release writer opts in with `hass/templates/home/shack-r5/page.html`. The same renderer reads the current eligible catalog, and the release writer pins the exact reviewed cuts. The six held items stay on disk and off the shelf and display. The previous writer continues to build its original layout. A separately signed undo restores every prior public byte and keeps the new paths. During undo, `/food/` forwards to the previous shelf and the display feed is cleared.

`prepare_release.py` creates both signed commits and builds them with `LiveEditor.build` in an issue-local clone. Give it the exact closed base commit and the private copy of the served baseline used for final rehearsal:

```sh
python3 -B storefront-designs/shack-r5/prepare_release.py <writer-repo> <closed-writer-sha> /home/user/agent-work/scratch/age-11139/release-final --day <YYYY-MM-DD> --public-base <private-public-copy>
```

AGE-8150 runs the existing `long_go.sh` and `undo_go.sh` with name `r5` and the absolute path to `attended_release.py`, using the appropriate AGE-8149 quiet slot. The adapter checks the installed code and the rehearsed writer and public manifests before handing the release to the existing publisher. The draft, exact-head review and CI gates apply to the code. Graham's release approval is a separate gate for the attended site release.
