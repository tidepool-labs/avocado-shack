# Ask the till (read only)

```json
{"name": "till_read", "executor": "till_read",
 "fields": {
  "item": {"type": "text", "max": 80},
  "question": {"type": "enum", "required": true, "choices": ["how_many", "in_stock", "low"]}}}
```

When: the owner asks what the till says. Examples: "how many shop towels do we have on the till?", "is honey in stock?",
"what's running low?".

How to fill: `question` is "how_many" for a count, "in_stock" for a yes or no, and "low" for the low-stock list. `item` is the
item name as he said it.

Apply: a read of the till's saved copy. Nothing is changed.
Status: the answer, in one or two lines.
