# Change the opening hours

```json
{"name": "hours", "version": "1.1.0", "cues": "hour|open|clos|(^| )(am|pm)( |$)|[0-9]|mon|tue|wed|thu|fri|sat|sun|week|daily|noon|midnight", "executor": "store_hours",
 "tests": ["hours-edit", "hp-hours-weekday-10", "cx-hours-not-notice", "cf-yes-hours"],
 "fields": {
  "hours": {"type": "text_list", "required": true, "max": 8, "ask": "What should the hours say?"}}}
```

## Use when
- The owner changes when the shop is open, from now on: "Change Saturday hours to 8am to 6pm", "we open at 10 on
  weekdays now", "closed Mondays from now on".

## Does NOT do
- A one-off closure or late opening on one day (a holiday, a power cut): `notice`.
- Words on the home page or an info page: `page_text`.

## How to fill
`shop.hours` holds the current lines. Return the COMPLETE new list of lines with only his change made. Keep the same
style as the current lines (for example "Monday–Friday 9am–6pm"). If a line also covers other days ("Saturday 9am–5pm ·
Closed Sunday"), keep the other days as they are.

## Examples
1. "Change Saturday hours to 8am to 6pm" -> the Saturday line becomes 8am–6pm, the rest unchanged.
2. "we open at 10 on weekdays now" -> the Monday–Friday line starts at 10am.
3. "change the saturday hours" (no times) -> ask_owner: what should the hours say?
4. "we're closed on Christmas Day" -> NOT this playbook: `notice`.

## Preview, apply, readback, undo, status
Preview: the old and new hours, and `Reply yes <code>`.
Apply: `store.set_hours`.
Readback: the served home and visit pages show the new hours.
Undo: `undo <code>`.
Status: "The website shows the new hours now."

## Change log
- 1.1.0 2026-12-08: Brief 12 sections (Use when, Does NOT do, Examples, linked tests).
- 1.0.0 2026-12-08: first version (AGE-2036).
