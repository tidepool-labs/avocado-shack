# Post or clear a notice or banner

```json
{"name": "notice", "version": "1.1.0", "cues": "notice|banner|clos|open|heads|announce|sign|post|message|today|tomorrow|holiday|christmas|xmas|eve|year|thanksgiving|back|late|early|day", "executor": "store_notice",
 "tests": ["notice-edit", "banner", "cx-holiday-notice", "nw-christmas", "nw-tomorrow-late"],
 "fields": {
  "action": {"type": "enum", "required": true, "choices": ["set", "clear"]},
  "kind": {"type": "enum", "choices": ["notice", "banner"]},
  "text": {"type": "text", "max": 160, "ask": "What should the notice say?"},
  "start": {"type": "date"},
  "until": {"type": "date"}}}
```

## Use when
- The owner wants a short message at the top of the website: "Post a notice: we are closed on Christmas Day", "put up a
  banner: fresh figs this week", "take the notice down".
- A one-off closure, late opening or early close on a given day.

## Does NOT do
- Opening hours that change from now on: `hours`.
- A deal with a price ("3 for $5"): `special`.
- A product's own description: `change_text`.

## How to fill
- `kind` is "notice" for shop news such as closures or changes, and "banner" for a promotion line.
- `text` is one short, plain sentence in his words, with no prices. Never add facts he did not give (no times, phone
  numbers or reasons he did not say).
- `until` is the last day it should show (YYYY-MM-DD). For a closure, that is the day of the closure. If he gave no end
  day, use 7 days from today.
- For a banner, `start` is the first day (today if he did not say). A banner runs for at most 31 days.
- To take one down, set `action` to "clear".

## Examples
1. "Post a notice: we are closed on Christmas Day" -> set, notice, until = this year's 12-25.
2. "put up a banner for the next week: fresh figs are in" -> set, banner, start today.
3. "notice: we open at 11 tomorrow" -> set, notice, until = tomorrow.
4. "can you put up a notice?" (no words for it) -> ask_owner: what should it say?
5. "we close at 5 on Saturdays from now on" -> NOT this playbook: `hours`.

## Preview, apply, readback, undo, status
Preview: the list of changes and `Reply yes <code>`.
Apply: `store.set_notice`, `store.set_banner`, `store.clear_notice` or `store.clear_banner`.
Readback: the served home page shows (or no longer shows) the line.
Undo: `undo <code>`.

## Change log
- 1.1.0 2026-12-08: Brief 12 sections (Use when, Does NOT do, Examples, linked tests); never add facts he did not give.
- 1.0.0 2026-12-08: first version (AGE-2036).
