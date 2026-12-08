# Change page text

```json
{"name": "page_text", "executor": "store_page",
 "fields": {
  "target": {"type": "enum", "required": true, "choices": ["intro", "story", "about", "getting-here", "policies", "faq"]},
  "title": {"type": "text", "max": 80},
  "text": {"type": "text", "required": true, "max": 900, "ask": "What should it say?"}}}
```

When: the owner changes the words on the home page or an info page. Examples: "change the home page intro to ...", "update
the about page: ...", "the getting here page should say parking is behind the shop".

How to fill:
- `target` is "intro" for the home intro line and "story" for the home story.
- For a page, `target` is "about", "getting-here", "policies" or "faq". `text` is the new body text in his words, with
  paragraphs separated by blank lines.
- `title` is only for a page, and only if he gave a new title.

Preview: the list of changes and `Reply yes <code>`.
Apply: `store.set_intro`, `store.set_story` or `store.set_page`.
Readback: the served page shows the new words.
Undo: `undo <code>`.
