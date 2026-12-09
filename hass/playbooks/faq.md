# Add, change or remove a question on the FAQ

```json
{"name": "faq", "version": "1.1.0", "cues": "faq|question|ask|answer|q and a", "executor": "store_faq",
 "tests": ["faq-add", "hp-faq-parking", "ms-faq-no-answer", "ud-undo-faq"],
 "fields": {
  "action": {"type": "enum", "required": true, "choices": ["set", "remove"]},
  "question": {"type": "text", "required": true, "max": 160, "ask": "Which question should it answer?"},
  "answer": {"type": "text", "max": 600, "ask": "What should the answer say?"}}}
```

## Use when
- The owner wants a question and answer on the website's Questions page: "add to the FAQ: do you take cards? yes, all
  cards", "remove the parking question".

## Does NOT do
- A whole page's text (about, getting here, policies): `page_text`.
- A short message at the top of the site: `notice`.

## How to fill
`question` ends with "?". For a change, use the exact question text from `shop.faq`. `answer` is 1-3 plain sentences in
his words, with no contact details. Never write an answer he did not give: ask for it.

## Examples
1. "add to the FAQ: do you take credit cards? yes, all major cards" -> action set, question + answer.
2. "add a question to the FAQ: is there parking? yes, free parking behind the shop" -> action set.
3. "add a question to the faq about parking" (no answer) -> ask_owner: what should the answer say?
4. "remove the parking question" -> action remove, question = the exact text from `shop.faq`.
5. "the getting here page should say parking is behind the shop" -> NOT this playbook: `page_text`.

## Preview, apply, readback, undo, status
Preview: the list of changes and `Reply yes <code>`.
Apply: `store.set_faq` or `store.remove_faq`.
Readback: the served Questions page shows the change.
Undo: `undo <code>`.

## Change log
- 1.1.0 2026-12-08: Brief 12 sections (Use when, Does NOT do, Examples, linked tests).
- 1.0.0 2026-12-08: first version (AGE-2036).
