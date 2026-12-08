# Hass playbooks (AGE-2036)

G asked on 2026-12-08 for a standard set of procedures, so that routine owner tasks run the same way every time, like adding a
product or taking one off.

With `host.json` `"brain": "simple"`, each owner message (his words, every photo, the open request and a short summary of
the shop) goes to one model call along with every playbook in this folder. The model returns one action: run a playbook
with its fields filled in, ask the owner one short question, or just reply. Code then checks the fields against that
playbook's `fields` schema and runs the playbook's `executor`, which is always the same code, so the result always has the
same shape. The checks, the preview card, the exact `yes <code>` approval, undo, STOP, the daily caps and the private
fields are code (`hass/simple/route.py`). A playbook cannot switch any of them off.

## One file per task

Each `*.md` file has:

- a JSON block (between the json code fence markers). This is the machine part:
  - `name`: the playbook name the model returns.
  - `executor`: the code step that turns the checked fields into editor operations or a till sentence (`hass/simple/executors.py`).
  - `fields`: a schema for each field:
    - `type`: `text`, `deal`, `money`, `int`, `enum`, `date`, `bool`, `product`, `photo`, `text_list` or `special`.
    - `required` and `max`.
    - `choices` (enum only).
    - `private`: never public.
    - `ask`: the one question asked when the field is missing.
- the prose. The model reads it along with the JSON block. It covers:
  - when the playbook applies, with example owner messages.
  - how to fill the fields (research from the photo and label, house style).
  - the preview and the approval line.
  - the apply step, the live readback and the undo.
  - the status message wording.

## Adding a task type

To add a task type, write one new file here: a JSON block with a new `name` and an existing `executor`. If no existing
executor fits, add one small function to `hass/simple/executors.py` that returns editor ops. Add a case for it to the
owner-chat suite. Do not add if-branches to the conversation.
