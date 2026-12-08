# Add, change or remove a question on the FAQ

```json
{"name": "faq", "executor": "store_faq",
 "fields": {
  "action": {"type": "enum", "required": true, "choices": ["set", "remove"]},
  "question": {"type": "text", "required": true, "max": 160, "ask": "Which question should it answer?"},
  "answer": {"type": "text", "max": 600, "ask": "What should the answer say?"}}}
```

When: the owner wants a question and answer on the website's Questions page. Examples: "add to the FAQ: do you take cards?
yes, all cards", "remove the parking question".

How to fill: `question` ends with "?". For a change, use the exact question text from `shop.faq`. `answer` is 1-3 plain
sentences in his words, with no contact details.

Preview: the list of changes and `Reply yes <code>`.
Apply: `store.set_faq` or `store.remove_faq`.
Readback: the served Questions page shows the change.
Undo: `undo <code>`.
