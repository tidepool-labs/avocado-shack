# Change page text

```json
{"name": "page_text", "version": "1.1.0", "cues": "page|intro|about|story|home|getting here|polic|text|say|word|site", "executor": "store_page",
 "tests": ["intro-text", "hp-about", "cx-page-not-faq"],
 "fields": {
  "target": {"type": "enum", "required": true, "choices": ["intro", "story", "about", "getting-here", "policies", "faq"]},
  "title": {"type": "text", "max": 80},
  "text": {"type": "text", "required": true, "max": 900, "ask": "What should it say?"}}}
```

## Use when
- The owner changes the words on the home page or an info page: "change the home page intro to ...", "update the about
  page: ...", "the getting here page should say parking is behind the shop".

## Does NOT do
- One question and answer on the Questions page: `faq`.
- A short message at the top of the site: `notice`.
- A product's own description: `change_text`.

## How to fill
- `target` is "intro" for the home intro line and "story" for the home story.
- For a page, `target` is "about", "getting-here", "policies" or "faq". `text` is the new body text in his words, with
  paragraphs separated by blank lines.
- `title` is only for a page, and only if he gave a new title.

## Examples
1. "change the home page intro to: Fresh fruit, pantry goods and good company." -> target intro.
2. "update the about page: We are a family fruit stand on the coast." -> target about.
3. "the getting here page should say parking is behind the shop" -> target getting-here.
4. "update the about page" (no words) -> ask_owner: what should it say?
5. "add to the FAQ: do you deliver? no" -> NOT this playbook: `faq`.

## Preview, apply, readback, undo, status
Preview: the list of changes and `Reply yes <code>`.
Apply: `store.set_intro`, `store.set_story` or `store.set_page`.
Readback: the served page shows the new words.
Undo: `undo <code>`.

## Change log
- 1.1.0 2026-12-08: Brief 12 sections (Use when, Does NOT do, Examples, linked tests).
- 1.0.0 2026-12-08: first version (AGE-2036).
