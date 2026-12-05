# Compact produce counter preview

Direction A, selected for phone review on December 5, 2026.

This preview uses the 170 existing public catalog records and their assigned gallery images. Every list thumbnail uses the same square frame and every item view uses the same large 4:3 gallery area. The item image precedes its name on narrow screens. The walk-through shelf photographs from the wireframes remain reference material.

Search accepts food, maker, and town terms. Item links retain the existing `?item=` format. Store address and hours help customers shop in person. The preview displays no fixture prices or stock. The Hiking Club and Newsletter links open the published pages.

## Run privately

Build from the repo root with Python 3.11 or later into a new directory:

```sh
python3 -B previews/produce-counter/build.py /tmp/avoshack-counter-review
python3 -m http.server 3175 --bind 127.0.0.1 --directory /tmp/avoshack-counter-review
```

The build reads the existing public allowlist and copies only the catalog, producer data, gallery images, logo, and preview interface. There are no data writes or integrations. Keep the HTTP server on loopback and use private access only. Use an SSH forward for review from another development machine.

## Review

The public catalog bytes at the audit revision and the preview's catalog bytes match. Browser checks covered 320, 360, 390, 430 and 1440 CSS pixels, all 170 catalog records, search and return, product-image order, a missing link and enlarged text. Axe-core reported zero violations on the home and raspberry product screens tested. Browser emulation does not replace testing on a handset.
