# Post or clear a notice or banner

```json
{"name": "notice", "executor": "store_notice",
 "fields": {
  "action": {"type": "enum", "required": true, "choices": ["set", "clear"]},
  "kind": {"type": "enum", "choices": ["notice", "banner"]},
  "text": {"type": "text", "max": 160, "ask": "What should the notice say?"},
  "start": {"type": "date"},
  "until": {"type": "date"}}}
```

When: the owner wants a short message at the top of the website. Examples: "Post a notice: we are closed on Christmas Day",
"put up a banner: fresh figs this week", "take the notice down".

How to fill:
- `kind` is "notice" for shop news such as closures or changes, and "banner" for a promotion line.
- `text` is one short, plain sentence in his words, with no prices.
- `until` is the last day it should show (YYYY-MM-DD). For a closure, that is the day of the closure. If he gave no end
  day, use 7 days from today.
- For a banner, `start` is the first day (today if he did not say). A banner runs for at most 31 days.
- To take one down, set `action` to "clear".

Preview: the list of changes and `Reply yes <code>`.
Apply: `store.set_notice`, `store.set_banner`, `store.clear_notice` or `store.clear_banner`.
Readback: the served home page shows (or no longer shows) the line.
Undo: `undo <code>`.
