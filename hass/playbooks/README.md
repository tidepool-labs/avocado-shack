# Hass playbooks (AGE-2036, AGE-2239)

G asked on 2026-12-08 for a standard set of procedures, so that routine owner tasks run the same way every time, like adding a
product or taking one off.

With `host.json` `"brain": "simple"`, each owner message (his words, every photo, the open request and a short summary of
the shop) goes to one model call along with every playbook in this folder. The model returns one action: run a playbook
with its fields filled in, ask the owner one short question, or just reply. Code then checks the fields against that
playbook's `fields` schema and runs the playbook's `executor`, which is always the same code, so the result always has the
same shape. The checks, the preview card, the exact `yes <code>` approval, undo, STOP, the daily caps and the private
fields are code (`hass/simple/route.py`). A playbook cannot switch any of them off.

## One file per task

Each `*.md` file has (Duet Brief 12, section 7.1; `hass/simple/playbooks.py` refuses a file without them):

- a JSON block (between the json code fence markers). This is the machine part:
  - `name`: the playbook name the model returns.
  - `version`: MAJOR.MINOR.PATCH. Bump it on any change and add a line to the change log.
  - `tests`: the owner-chat suite case ids that exercise this playbook (the suite checks that each id exists).
  - `executor`: the code step that turns the checked fields into editor operations or a till sentence (`hass/simple/executors.py`).
  - `fields`: a schema for each field:
    - `type`: `text`, `deal`, `money`, `int`, `enum`, `date`, `bool`, `product`, `photo`, `text_list`, `letter` or `special`.
    - `required` and `max`.
    - `choices` (enum only).
    - `private`: never public.
    - `ask`: the one question asked when the field is missing.
- the prose, which the model reads along with the JSON block:
  - `## Use when`: when the playbook applies, with owner messages.
  - `## Does NOT do`: the near misses, each routed to another playbook by its name in backticks (checked to exist).
  - `## How to fill` (optional): how to fill the fields (research from the photo and label, house style).
  - `## Examples`: at least 4, including at least one "NOT this playbook".
  - the preview and the approval line, the apply step, the live readback, the undo and the status wording.
  - `## Change log`.

## Rails that no playbook can change (code)

- The model must quote the owner's own words that ask for a change (`evidence`). Code checks that the quote is a
  word-for-word run of one of his messages (never photo or product text), says something beyond "this" or "the", and
  matches the playbook's optional `cues` regex in the JSON block (an hours change needs an hours word). A miss is sent
  back once, then Hass asks one short question. A photo with no words can only start a new card.
- Every change is a preview card with a code. Only `yes <code>` approves it, and the code is the change's one key: a
  second yes, a yes to a replaced or cancelled card, or a code that matches nothing never writes again.

## Adding a task type

To add a task type, write one new file here: a JSON block with a new `name` and an existing `executor`. If no existing
executor fits, add one small function to `hass/simple/executors.py` that returns editor ops. Add cases for it to the
owner-chat suite (a happy path, a missing field and the nearest confusable playbook) and list them in `tests`. Do not add
if-branches to the conversation.
