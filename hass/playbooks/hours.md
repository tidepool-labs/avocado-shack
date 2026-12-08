# Change the opening hours

```json
{"name": "hours", "executor": "store_hours",
 "fields": {
  "hours": {"type": "text_list", "required": true, "max": 8, "ask": "What should the hours say?"}}}
```

When: the owner changes when the shop is open. Examples: "Change Saturday hours to 8am to 6pm", "we open at 10 on weekdays
now", "closed Mondays from now on".

How to fill: `shop.hours` holds the current lines. Return the COMPLETE new list of lines with only his change made. Keep
the same style as the current lines (for example "Monday–Friday 9am–6pm"). If a line also covers other days ("Saturday
9am–5pm · Closed Sunday"), keep the other days as they are.
A one-off closure on a single day (a holiday) is a `notice`, not the hours.

Preview: the old and new hours, and `Reply yes <code>`.
Apply: `store.set_hours`.
Readback: the served home and visit pages show the new hours.
Undo: `undo <code>`.
Status: "The website shows the new hours now."
