# Simple brain: one model call and playbooks (AGE-2036)

G asked on 2026-12-08 for owner chat to be built much more simply: the model reads each message and does the job, using
a standard set of procedures so that routine work always runs the same way.

## What happens to one owner message (`hass/simple/route.py`)

1. **Rails first, in code.** Exact words never reach the model, and the classic code answers them the same way every
   time. These are `yes <code>`, `no`, `cancel`, `stop`, `resume changes`, `undo`, `status`, `help`, till codes and unknown
   codes. Duplicates, other senders, edits and echoes are settled before this point.
2. A complete weekly offer such as “strawberries 2 for 7 through Sunday” goes straight to the special
   playbook. The owner supplies the exact price and last day. Only that deal line may show an offer.
   The preview and approval apply to the website alone. **Photos** use the classic photo checks.
   Send “Newsletter” with a colon and the full text or as a caption on up to four page photos. For separate
   messages label each photo “Newsletter 1 of 3”, “Newsletter 2 of 3”, and so on. The local reader compares
   two transcriptions. It asks for a clearer copy on a mismatch, an uncertain word or an advert. Only the
   words appear on the dated page. The existing article stays below the new one. No mailing is sent.
3. **One brain call** (`hass/simple/brain.py`) is made on the host's cloud route (`interpreter`: Claude Sonnet through the
   Hermes profile, or Codex). It gets the text, every photo, the open request, a summary of the shop (products with ids,
   hours, notice, specials, FAQ, today's date) and every playbook. It returns ONE action:
   - run a playbook with its fields filled in,
   - ask the owner one question, or
   - reply without changing anything.
4. **Code checks** the fields against the playbook's schema (`hass/simple/playbooks.py`). A missing field asks that
   field's own question. Then the playbook's executor (`hass/simple/executors.py`) turns the fields into editor ops.
   For a new listing the model identifies the product front by its contents, even if a side arrived first.
   Other views stay with that item as private source material. A missing or uncertain front needs one question.
   Loose produce has no package front. Different products need an owner choice before a card can be made.
   With `houseRender` enabled, a new product description must fit the shop's measured style. If an otherwise
   eligible description fails a hard check, the same model can try once more using only the checked name and
   description. This text-only call counts against the daily limit. Code checks the new description, the
   private fields and the prepared listing again. A failed correction leaves any earlier preview unchanged.
   For a new request Hass keeps the photo and selling price so the owner can try again.
5. Those ops go through the **same rails as every change**:
   - `editor.prepare`
   - the live content gate (claims, protected fields, operations allowed live)
   - the rendered preview card
   - the exact `yes <code>`
   - the release engine's caps and readback
   - `undo <code>`

   Cost, quantity and supplier are kept only in the private intake record beside the card. That record is saved when the
   card is applied. Till changes go to the till desk, which keeps its attended session, caps and code. Every chat is
   recorded in the transcript, as before.
6. When the model is unavailable during photo intake, Hass keeps the photos and any price reply together
   for another attempt. Other messages can still fall back to the classic path.

The procedures live in `hass/playbooks/*.md`, one file per task. A new task type is a new file, not a new branch in the
conversation (see `hass/playbooks/README.md`).

## Switch and undo

`host.json` `"brain"` is optional:

- absent or `"classic"`: today's path.
- `"simple"`: the path described above. It needs the cloud interpreter route; without that route, Hass stays classic.

Switching on (live): back up host.json first, set `"brain": "simple"` in the copy, then restart the Hass worker. To undo,
restore the backup, or set `"brain": "classic"`, and restart the worker.

## Scorecard

The private owner-chat suite (AGE-2033) replays more than 25 realistic owner messages on throwaway state copies. Nothing is
published and nothing is written to Clover. It runs both brains on one code checkout and prints them side by side. The
switch is allowed only when NEW passes at least as many cases as OLD, with 0 rail violations.

Known gaps:

- changing the website price or the name of a product that is already listed. There is no live operation for these yet,
  so Hass says so plainly.
- a new maker profile for a new brand.
- the brain call runs inside the conversation's write transaction, as the classic listing brain does.
